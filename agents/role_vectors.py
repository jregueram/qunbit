"""Index measured role evidence in two independent local vector spaces."""
from array import array
from contextlib import closing
import math
import time

from agents.role_advisory import connect, VERSION
from agents.role_inference import embeddings, evidence_packet
from engines.inference.ollama_local import MODELS


def cosine(left,right):
    a=sum(v*v for v in left)
    b=sum(v*v for v in right)
    return sum(x*y for x,y in zip(left,right))/math.sqrt(a*b) if a and b else None


def index_one(directory, embed=embeddings, *, yield_to=None):
    with closing(connect(directory)) as db:
        row=db.execute("""SELECT c.cycle FROM cohorts c WHERE c.protocol=? AND c.purpose IN ('bootstrap','learning','refresh')
            AND EXISTS(SELECT 1 FROM role_receipts r WHERE r.cycle=c.cycle AND r.state!='suspended')
            AND (SELECT count(*) FROM vector_runs v WHERE v.cycle=c.cycle)<2 ORDER BY seq LIMIT 1""",(VERSION,)).fetchone()
        if not row:
            return "idle"
        cycle=row[0]
        rows=db.execute("SELECT * FROM role_receipts WHERE cycle=? AND state!='suspended' ORDER BY role",
                        (cycle,)).fetchall()
        for model in (MODELS["memory"],MODELS["embedding"]):
            if not db.execute("SELECT 1 FROM vector_runs WHERE model=? AND cycle=?",(model,cycle)).fetchone():
                break
        else:
            return "idle"
        # BGE compares the same analyst across earlier samples; Nomic finds related evidence
        # across distinct analysts in this sample. Generated prose is never a measured label.
        texts=[]
        for row in rows:
            packet=evidence_packet(row)
            text=f"{packet['role']}. {packet['measurement']} Fuente: {packet['source']}"
            texts.append(text if model==MODELS["memory"] else "clustering: "+text)
        requesting=model==MODELS["memory"]
        if requesting:
            texts.append("Recupera evidencia medida sobre predicciones vencidas, cobertura y calibración de los analistas.")
        vectors=embed(model,texts,yield_to=yield_to) if yield_to is not None else embed(model,texts)
        query=vectors.pop() if requesting else None
        stored=[]
        for row,vec in zip(rows,vectors,strict=True):
            role=row["role"]
            if model==MODELS["memory"]:
                candidates=[(r[0],r[1],array("f",r[2])) for r in db.execute(
                    """SELECT v.role,v.cycle,v.vector FROM evidence_vectors v JOIN cohorts c USING(cycle)
                    WHERE v.role=? AND v.model=? AND v.cycle!=? ORDER BY c.seq DESC LIMIT 12""",(role,model,cycle))]
            else:
                candidates=[(r["role"],cycle,v) for r,v in zip(rows,vectors) if r["role"]!=role]
            nearest=max(((cosine(vec,other),rid,rcycle) for rid,rcycle,other in candidates),default=None)
            score,rid,rcycle=nearest if nearest else (None,None,None)
            stored.append((cycle,role,model,array("f",vec).tobytes(),rid,rcycle,score))
        with db:
            if query is not None:
                ranked=sorted(((cosine(query,vec),r["role"]) for r,vec in zip(rows,vectors)),reverse=True)
                db.executemany("INSERT OR IGNORE INTO retrieval_hits VALUES(?,?,?,?)",
                               [(cycle,role,model,score) for score,role in ranked[:3]])
            db.executemany("INSERT OR IGNORE INTO evidence_vectors VALUES(?,?,?,?,?,?,?)",stored)
            db.execute("INSERT OR IGNORE INTO vector_runs VALUES(?,?,?,?,?)",
                       (cycle,model,len(vectors[0]),len(rows),time.time()))
        return "completed"
