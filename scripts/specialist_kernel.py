"""Portable, fixed specialist algorithms. Input is data only. No shell, network or orders."""
from base64 import b64encode,b64decode
import hashlib
import json
import math
import zlib

VERSION="native-specialists-1"
STANDARD=(1,2,4,5,9,11,12,13,16,22,24,27,36,37,39,40)
GROUPS={"market":(3,7,8,10,17,18,19,20,23,25,26,35),
        "models":(6,21,28,29,30,31,32,33,34),"trades":(14,15,38)}
LIMIT=524288


def encode(v):
    return json.dumps(v,allow_nan=False,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()


def digest(v):
    return hashlib.sha256(encode(v)).hexdigest()


def pack(v):
    data=encode(v)
    if len(data)>LIMIT:raise ValueError("oversize")
    return b64encode(zlib.compress(data,3)).decode()


def unpack(data):
    if not isinstance(data,str) or len(data)>160000:raise ValueError("oversize")
    dec=zlib.decompressobj()
    raw=dec.decompress(b64decode(data,validate=True),LIMIT+1)
    if len(raw)>LIMIT or not dec.eof or dec.unused_data or dec.unconsumed_tail:
        raise ValueError("invalid packet")
    return json.loads(raw)


def normalize(item):
    if isinstance(item,dict):return {str(k):normalize(v) for k,v in item.items()}
    if isinstance(item,(list,tuple)):return [normalize(v) for v in item]
    if isinstance(item,float):
        if not math.isfinite(item):raise ValueError("nonfinite")
        return float(format(item,".12g"))
    return item


def unavailable(group,why="insufficient"):
    return dict(status="sin datos",summary=f"Falta evidencia válida del grupo {group} ({why}).",
                metrics={},source="Libro nativo USD/USDT",kind="diagnóstico",
                data_at=None,quality="Sin valoración",duration_ms=None)


def calculate(packet):
    from agents.analysts import FUNCTIONS
    from agents import native_market_evidence,native_model_evidence,native_trade_evidence
    if packet["version"]!=VERSION:raise ValueError("specialist version")
    active=set(packet["roles"])
    if not active.issubset(range(1,41)):raise ValueError("role")
    base=packet["standard"]
    out={}
    for n in STANDARD:
        if n not in active:continue
        names,func=FUNCTIONS[n]
        if not all(k in base for k in names):
            out[n]=unavailable("/".join(names))
            continue
        try:
            e=base[names[0]]
            summary,metrics=func(*(base[key]["data"] for key in names))
            out[n]=dict(summary=summary,metrics=metrics,source=e["source"],kind=e["kind"],
                        data_at=e["data_at"],quality=e["quality"],status="funcional",duration_ms=None)
        except (KeyError,ValueError,TypeError,IndexError,ArithmeticError) as exc:
            out[n]=unavailable(names[0],type(exc).__name__)
    for name,mod in (("market",native_market_evidence),("models",native_model_evidence),
                     ("trades",native_trade_evidence)):
        if not active.intersection(GROUPS[name]):continue
        result={}
        if packet.get(name) is not None:
            try:
                result=mod.calculate(packet[name])
            except (KeyError,ValueError,TypeError,IndexError,ArithmeticError,AttributeError):
                pass
        for n in GROUPS[name]:
            if n in active:
                item=result.get(n,result.get(str(n)))
                out[n]=item if item else unavailable(name)
    if set(out)!=active:raise ValueError("incomplete review")
    for n,op in out.items():
        op["duration_ms"]=None
        op["native_specialist"]=n not in STANDARD
    return normalize(out)

