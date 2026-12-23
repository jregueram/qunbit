"""Local semantic comparisons on public headlines. Never on the trading thread."""
from hashlib import sha256
import json
import math
from pathlib import Path
import time

from backend.research_pool import public_titles
from engines.inference import ollama_local
from engines.inference.host_capacity import INFERENCE_THREADS
from engines.inference.resource_manager import compute_slot
from engines.quantum.observer_health import atomic_json

FILE = "news-vectors-local.json"
MODEL = ollama_local.MODELS["memory"]


def compare(vectors, n):
    if not isinstance(vectors,list) or len(vectors) != n or n < 2:
        raise ValueError("Incomplete news vectors")
    normalized = []
    for row in vectors:
        if (not isinstance(row,list) or len(row)!=1024 or
                any(type(x) not in (int,float) or not math.isfinite(x) for x in row)):
            raise ValueError("Invalid news vector")
        norm = math.hypot(*row)
        if not math.isfinite(norm) or norm == 0:
            raise ValueError("Zero news vector")
        normalized.append([x/norm for x in row])
    scores=[math.sumprod(a,b) for i,a in enumerate(normalized) for b in normalized[:i]]
    return dict(pairs=len(scores), similar_pairs=sum(s>=.85 for s in scores),
                threshold=.85, max_similarity=round(max(scores),5))


def refresh(directory, now=None, slot_timeout=0):
    now = time.time() if now is None else now
    path = Path(directory) / FILE
    titles = public_titles(directory,now)
    if len(titles)<2:
        return
    key = sha256(json.dumps(titles,ensure_ascii=True).encode()).hexdigest()
    if path.is_file():
        prior=json.loads(path.read_bytes())
        if prior.get("input_sha256")==key and 0<=now-prior["at"]<3600:
            return prior
    # The normal model gate has precedence. No download, model switch or wait
    # when a foreground workload already owns the slot.
    with compute_slot(timeout=slot_timeout):
        start=time.monotonic()
        out=ollama_local.request("/api/embed", dict(model=MODEL,input=titles,
            truncate=False,keep_alive="5s",options=dict(num_thread=INFERENCE_THREADS)), timeout=45)
        if out.get("model") != MODEL:
            raise ValueError("Unexpected embedding model")
        elapsed=round((time.monotonic()-start)*1000,2)
        models=ollama_local.request("/api/ps",timeout=3).get("models",[])
        loaded=next((m for m in models if m.get("name")==MODEL),{})
    proof=compare(out.get("embeddings"),len(titles))
    receipt=dict(model=MODEL, at=time.time(), input_sha256=key, headlines=len(titles),
                 vram_bytes=loaded.get("size_vram"), model_bytes=loaded.get("size"),
                 elapsed_ms=elapsed, scope="research_only", **proof)
    atomic_json(path,receipt)
    return receipt
