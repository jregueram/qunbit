"""Bounded, read-only comparison of already installed local role models.

Run from the source root with python -m scripts.profile_role_router_v2.
One serial request per model. Does not add choices to the advisory journal.
"""
import argparse
from contextlib import closing
import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import threading
import time

from agents import model_router_v2 as router, role_advisory, role_inference
from agents.role_checks import exercise
from agents.role_vectors import cosine
from engines.inference import role_cuda
from engines.inference.host_capacity import available_mib
from engines.inference.ollama_local import MODELS, EMBEDDING_MODELS
from engines.inference.resource_manager import ComputeBusy, compute_slot

ROLES = (1,4,6,8,14,26,30,36)
TEXTS = [
    "La desviación de los retornos se duplicó, aumenta la volatilidad.",
    "Cinco fuentes independientes verificaron la noticia.",
    "La comisión de ida y vuelta impide obtener rentabilidad neta.",
    "¿La variabilidad de precios ha aumentado?",
    "¿Cuántos medios de comunicación contrastaron el titular?",
    "¿Qué gastos de transacción eliminan el beneficio?"
]


def freeze(root, cutoff, ids=ROLES):
    rows, packets, expected = [], [], {}
    with closing(role_advisory.read(root/role_advisory.FILE)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        for role in ids:
            r=db.execute("""SELECT role,source_json,fingerprint FROM role_receipts
                WHERE role=? AND finished<=? AND state='completed' AND grounding='supported'
                AND check_version=? ORDER BY finished DESC LIMIT 1""",(role,cutoff,router.CHECK)).fetchone()
            if not r or hashlib.sha256(r["source_json"].encode()).hexdigest()!=r["fingerprint"]:
                raise ValueError("Unverified frame")
            s=exercise(role,json.loads(r["source_json"]),r["fingerprint"])
            packet={k:s[k] for k in ("question","choices","evidence")}
            packet.update(id=role,role=role_advisory.assignment(role)["name"])
            packets.append(packet)
            rows.append(dict(role=role))
            expected[str(role)]=s["expected"]
    return rows,packets,expected


def scores(reply, expected):
    if not expected:
        vectors=reply["embeddings"]
        dim=1024 if reply["model"]==MODELS["memory"] else 768
        if len(vectors)!=6 or any(len(v)!=dim for v in vectors):
            raise ValueError("Embedding size")
        correct=sum(max(range(3),key=lambda j:cosine(query,vectors[j]))==i
                    for i,query in enumerate(vectors[3:]))
        return dict(correct=correct,total=3,task="retrieval",dim=dim)
    output=json.loads(reply["message"]["content"])
    if not isinstance(output,dict) or set(output)!=set(expected) or any(v not in ("A","B","C") for v in output.values()):
        raise ValueError("Invalid structure")
    return dict(correct=sum(output[k]==v for k,v in expected.items()),total=len(output),task="classification")


def local_batch(endpoint,payload,priority,max_wait):
    """Bound HTTP time including loading. Never save or output private reasoning."""
    client=http.client.HTTPConnection("127.0.0.1",11434,timeout=max_wait)
    done=threading.Event()
    result={}
    started=time.monotonic()
    def receive():
        try:
            client.request("POST",endpoint,body=role_inference.encode(payload).encode(),
                           headers={"Content-Type":"application/json"})
            with client.getresponse() as resp:
                if resp.status!=200:
                    raise ValueError("Ollama response")
                if endpoint=="/api/embed":
                    result.update(json.loads(resp.read()))
                else:
                    texts=[]
                    first=None
                    for line in resp:
                        item=json.loads(line)
                        t=item.get("response") or (item.get("message") or {}).get("content")
                        if t:
                            if first is None:
                                first=time.monotonic()-started
                            texts.append(t)
                        if item.get("done"):
                            result.update(item)
                            result.update(message=dict(content="".join(texts)),first_visible_s=first)
                            break
        except Exception as exc:
            result.update(error=type(exc).__name__)
        finally:
            done.set()
    client.connect()
    sock=client.sock
    threading.Thread(target=receive,daemon=True).start()
    try:
        while not done.wait(.4):
            if priority():
                raise ComputeBusy("Priority")
            if time.monotonic()-started>max_wait:
                raise TimeoutError("Profile deadline")
    finally:
        if not done.is_set():
            import socket
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
            done.wait(2)
        client.close()
    if result.get("model")!=payload["model"] or (endpoint!="/api/embed" and not result.get("done")):
        raise ValueError("Incomplete reply")
    return result


def profile(root, model, frame, device, deadline):
    rows,packets,expected=frame
    def priority():
        try:
            return role_advisory.urgent(root,time.time()) or time.monotonic()>deadline
        except sqlite3.Error:
            return True
    if priority():
        raise ComputeBusy("Urgent")
    if model in EMBEDDING_MODELS:
        expected=None
        inputs=TEXTS if model==MODELS["memory"] else ["search_document: "+t for t in TEXTS[:3]]+["search_query: "+t for t in TEXTS[3:]]
        endpoint,payload="/api/embed",dict(model=model,input=inputs,keep_alive=0)
    else:
        endpoint,payload,_,_,_=role_inference.request_for(rows,packets,model,route={"num_ctx":2048})
        payload.update(stream=True,keep_alive=0)
    with compute_slot(timeout=0):
        if priority():
            raise ComputeBusy("Urgent")
        free=available_mib()
        hw=role_cuda.telemetry()
        if device!="ollama" and (not hw or hw["temp_c"]>74 or hw["free_vram_mib"]<6500):
            raise ComputeBusy("GPU busy")
        done=threading.Event()
        samples=[]
        def measure():
            while not done.wait(.6):
                gpu=role_cuda.telemetry()
                samples.append((available_mib(),gpu.get("used_vram_mib"),gpu.get("temp_c"),gpu.get("gpu_pct")))
        sampler=threading.Thread(target=measure,daemon=True)
        sampler.start()
        start=time.monotonic()
        try:
            if device=="ollama":
                response=local_batch(endpoint,payload,priority,65)
            else:
                response=role_cuda.generate(payload,priority,device=device)
        finally:
            elapsed=time.monotonic()-start
            done.set()
            sampler.join(1)
    timings={k:response.get(k) for k in ("first_visible_s","prompt_eval_count","eval_count","load_duration",
                                          "prompt_eval_duration","eval_duration","total_duration")}
    if timings["eval_duration"] and timings["eval_count"]:
        timings["tokens_s"]=round(timings["eval_count"]*1e9/timings["eval_duration"],3)
    return dict(model=model,backend=response.get("backend","ollama"),at=time.time(),wall_s=round(elapsed,4),
                ram_free_before_mib=free,ram_free_min_mib=min((r[0] for r in samples if r[0]),default=None),
                vram_peak_mib=max((r[1] for r in samples if r[1]),default=None),
                temperature_peak_c=max((r[2] for r in samples if r[2]),default=None),
                gpu_peak_pct=max((r[3] for r in samples if r[3] is not None),default=None),
                energy_wh=None, **scores(response,expected), **timings)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--seconds",type=int,default=360)
    p.add_argument("--cutoff",type=float,default=time.time())
    p.add_argument("--models",nargs="+",choices=sorted(MODELS),default=list(MODELS))
    p.add_argument("--cuda",action="store_true")
    args=p.parse_args()
    if not 60<=args.seconds<=1200 or args.cutoff>time.time():
        raise ValueError("Bounded profile required")
    root=Path("data/qunbit-v02")
    installed,_=router.inventory()
    frame=freeze(root,args.cutoff)
    end=time.monotonic()+args.seconds
    digest=hashlib.sha256(role_inference.encode(frame[1]).encode()).hexdigest()
    print(json.dumps(dict(cutoff=args.cutoff,role_ids=ROLES,batch=digest)),flush=True)
    for role in dict.fromkeys(args.models):
        model=MODELS[role]
        for device in (("ollama","CUDA0") if args.cuda and model in role_cuda.GGUF else ("ollama",)):
            if model not in installed:
                continue
            while time.monotonic()<end:
                try:
                    if (available_mib() or 0)<installed[model]["mib"]+4096 or role_advisory.urgent(root,time.time()):
                        raise ComputeBusy("Headroom")
                    with closing(role_advisory.read(root/role_advisory.FILE)) as db:
                        if db.execute("""SELECT 1 FROM role_receipts WHERE state IN ('running','pending')
                                OR (state='retrying' AND next_try<=?) LIMIT 1""",(time.time()+60,)).fetchone():
                            raise ComputeBusy("Active specialist")
                    stats=profile(root,model,frame,device,end)
                    print(json.dumps(dict(stats,manifest=installed[model]["digest"])),flush=True)
                except ComputeBusy:
                    time.sleep(5)
                    continue
                except (OSError,ValueError,RuntimeError,KeyError,TypeError,sqlite3.Error) as exc:
                    print(json.dumps(dict(model=model,backend=device,error=type(exc).__name__)),flush=True)
                time.sleep(4)
                break
            if time.monotonic()>=end:
                return


if __name__=="__main__":
    main()
