"""Negotiate the installed inference profile independently from account authorization."""
import json
import time
from backend.identity import Denied

VERSION=1
RUNTIME="llama.cpp-b12986-android-arm64"
IOS_RUNTIME="llama.cpp-b12986-ios-arm64"
MODEL="Qwen2.5-0.5B-Instruct-Q4_K_M"
DIGEST="74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db"
COUNTERS={"gguf-exact","utf8-upper-bound"}
TTL=1800
FIELDS={"protocol","cpu_class","runtime_id","model_id","model_sha256","context_tokens","max_output_tokens",
        "safety_tokens","counting_mode"}
SCHEMA="""CREATE TABLE IF NOT EXISTS mobile_capacity_profiles(
    worker TEXT PRIMARY KEY, observed REAL NOT NULL, body TEXT NOT NULL) WITHOUT ROWID"""


def basic():
    return dict(protocol=1,cpu_class="simple",runtime_id=None,model_id=None,model_sha256=None,
                context_tokens=0,max_output_tokens=0,safety_tokens=0,counting_mode="none",
                input_token_budget=0,max_prompt_bytes=0)


def telemetry(value):
    limits={"free_ram_mib":1048576,"concurrency":32,"sample_input_tokens":32768,
            "sample_elapsed_ms":600000,"sample_at":4102444800}
    if not isinstance(value,dict) or set(value)-set(limits):
        raise Denied(400,"Medición de capacidad inválida")
    for name,v in value.items():
        if v is not None and (type(v) is not int or not 0<=v<=limits[name]):
            raise Denied(400,"Medición fuera de rango")
    return dict(value)


def normalize(raw):
    if raw is None:
        return basic()
    if not isinstance(raw,dict) or set(raw)-{"telemetry"}!=FIELDS or type(raw.get("protocol")) is not int or raw["protocol"]!=VERSION:
        raise Denied(400,"Perfil de capacidad incompatible")
    metrics={"telemetry":telemetry(raw["telemetry"])} if "telemetry" in raw else {}
    for key in ("context_tokens","max_output_tokens","safety_tokens"):
        if type(raw[key]) is not int or not 0<=raw[key]<=32768:
            raise Denied(400,"Presupuesto de inferencia invalido")
    if raw["cpu_class"] not in ("simple","extended"):
        raise Denied(400,"Perfil de CPU desconocido")
    if not raw["context_tokens"]:
        if (any(raw[k] is not None for k in ("runtime_id","model_id","model_sha256")) or raw["max_output_tokens"]!=0 or raw["safety_tokens"]!=0) or raw["counting_mode"]!="none":
            raise Denied(400,"Perfil sin modelo incoherente")
        return dict(basic(),cpu_class=raw["cpu_class"],**metrics)
    if (raw["runtime_id"] not in (RUNTIME,IOS_RUNTIME) or raw["model_id"]!=MODEL or raw["model_sha256"]!=DIGEST
            or raw["context_tokens"]!=2048 or raw["max_output_tokens"]!=8
            or raw["safety_tokens"]!=64 or raw["counting_mode"] not in ("gguf-exact","utf8-upper-bound")):
        raise Denied(400,"Configuracion fuera de los limites del runtime")
    if raw["runtime_id"]==IOS_RUNTIME:
        sample=metrics.get("telemetry",{}); tokens=sample.get("sample_input_tokens"); ms=sample.get("sample_elapsed_ms")
        if raw["counting_mode"]!="gguf-exact" or type(tokens) is not int or not 1<=tokens<=1976 or type(ms) is not int or not 1<=ms<=80000 or type(sample.get("sample_at")) is not int:
            raise Denied(400,"El perfil iOS necesita una muestra local válida.")
    budget=raw["context_tokens"]-raw["max_output_tokens"]-raw["safety_tokens"]
    return dict(raw,input_token_budget=budget,max_prompt_bytes=max(0,budget-160))


def save(db,worker,profile,now=None):
    now=time.time() if now is None else now
    db.execute(SCHEMA)
    db.execute("""INSERT INTO mobile_capacity_profiles VALUES(?,?,?) ON CONFLICT(worker)
        DO UPDATE SET observed=excluded.observed,body=excluded.body
        WHERE mobile_capacity_profiles.body!=excluded.body OR mobile_capacity_profiles.observed<=excluded.observed-30""",
        (worker,now,json.dumps(profile,separators=(",",":"),sort_keys=True)))


def get(db,worker,now=None):
    now=time.time() if now is None else now
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mobile_capacity_profiles'").fetchone():
        return dict(basic(),last_seen=None,fresh=False)
    r=db.execute("SELECT observed,body FROM mobile_capacity_profiles WHERE worker=?",(worker,)).fetchone()
    if not r or not now-TTL<=r[0]<=now:
        return dict(basic(),last_seen=r[0] if r else None,fresh=False)
    return dict(json.loads(r[1]),last_seen=r[0],fresh=True)
