"""Measured role observations, distinct from model hypotheses, for cooperative studies."""
from contextlib import closing
import datetime
import hashlib
import json
from pathlib import Path

from agents.role_advisory import FILE, context, read
from agents.role_inference import evidence_packet
import sqlite3


def inputs(directory, now):
    path=Path(directory)/FILE
    if not path.is_file():
        return []
    notes=context(directory,now=now,roles={6,30,32},limit=3)
    if not notes:
        return []
    try:
        with closing(read(path)) as db:
            db.row_factory=sqlite3.Row
            results=[]
            for note in notes:
                row=db.execute("SELECT * FROM role_receipts WHERE cycle=? AND role=?",
                               (note["cycle"],note["role"])).fetchone()
                if not row or hashlib.sha256(row["source_json"].encode()).hexdigest()!=note["fingerprint"]:
                    continue
                packet=evidence_packet(row)
                if packet["status"]!="funcional":
                    continue
                at=packet["data_at"]
                if at and datetime.datetime.fromisoformat(at).timestamp()>now:
                    continue
                results.append({"role":row["role"],"cycle":row["cycle"],"fingerprint":row["fingerprint"],
                    "semantic_matches":related(directory,row["role"]),
                    "measurement":{"summary":packet["measurement"],"source":packet["source"],
                        "metrics":packet["metrics"],"data_at":at,"quality":packet["quality"]},
                    "shadow_hypothesis":{"model":row["actual_model"],"summary":row["summary"],"finished":row["finished"]}})
            return results
    except (sqlite3.Error,ValueError):
        return []


def related(directory, role):
    """Retrieve role observations selected by indexed evidence. Never present similarity as correctness."""
    path=Path(directory)/FILE
    if not path.is_file():
        return []
    with closing(read(path)) as db:
        row=db.execute("""SELECT v.cycle FROM vector_runs v JOIN cohorts c USING(cycle)
            WHERE v.n>0 GROUP BY v.cycle HAVING count(DISTINCT v.model)=2 ORDER BY c.seq DESC LIMIT 1""").fetchone()
        if not row:
            return []
        cycle=row[0]
        result=[]
        hits=db.execute("""SELECT r.role,r.source_json,h.model,h.score FROM retrieval_hits h
            JOIN role_receipts r ON r.role=h.role AND r.cycle=h.cycle WHERE h.cycle=?
            ORDER BY h.score DESC LIMIT 1""",(cycle,)).fetchall()
        hits+=db.execute("""SELECT r.role,r.source_json,v.model,v.similarity FROM evidence_vectors v
            JOIN role_receipts r ON r.role=v.nearest_role AND r.cycle=v.nearest_cycle
            WHERE v.cycle=? AND v.role=? AND v.nearest_role!=v.role ORDER BY v.similarity DESC LIMIT 1""",
            (cycle,role)).fetchall()
        for rid,raw,model,score in hits:
            data=json.loads(raw)
            result.append({"role":rid,"cycle":cycle,"model":model,"similarity":round(score,4),
                           "observed":data["summary"][:120],"scope":"semantic_match_only"})
        return result
