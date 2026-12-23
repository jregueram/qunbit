"""Bounded deterministic CPU kernels, anonymous inputs. All estimates are research-only."""
import json
from math import isqrt

KIND="public_risk_lab_v1"
VERSION=1


def admissible(p):
    if not isinstance(p,dict) or set(p)!={"task","rows"}:return False
    r=p["rows"]
    if not isinstance(r,list):return False
    if p["task"]=="regime":
        return 96<=len(r)<=141 and all(type(x) is int and abs(x)<=10000 for x in r)
    if p["task"]!="paired" or not 1<=len(r)<=128:return False
    return (isinstance(r[0],list) and len(r[0]) in (5,6) and all(
        isinstance(a,list) and len(a)==len(r[0]) and a[-1]==0
        and all(type(x) is int and abs(x)<=10**10 for x in a) for a in r))


def paired(rows):
    # Paired differences and downside sums retain precision across partitions.
    return {"n":len(rows),"arms":[[sum(a),sum(x*x for x in a),sum(min(x,0)**2 for x in a),
        sum(max(0,x) for x in a),sum(min(0,x) for x in a),
        sum((x-b[0])**2 for x,b in zip(a,rows)),sum(x>b[0] for x,b in zip(a,rows))]
        for a in zip(*rows)]}


def regime(v):
    # Non-overlapping triple returns (bps, additive approximation), rolling origin.
    # Tune on the first segment, report the last six untouched triples separately.
    z=[sum(v[i:i+3]) for i in range(len(v)%3,len(v),3)]
    split=len(z)-6
    def predict(i,k):
        if k==0:return 0
        n=(3,6,12)[(abs(k)-1)%3]
        return (1 if k>0 else -1)*sum(z[i-n:i])//n
    def error(k,a,b):
        return sum(abs(z[i]-predict(i,k)) for i in range(a,b))
    best=min((0,1,-1,2,-2,3,-3),key=lambda k:error(k,12,split))
    ordered=sorted(z)
    sse=sum(x*x for x in z)
    return dict(choice=best,forecast_bp=predict(len(z),best),n=len(z),test=6,
        test_ae_bp=error(best,split,len(z)),zero_ae_bp=error(0,split,len(z)),
        rms_bp=isqrt(sse//len(z)),downside_bp=ordered[len(z)//10],
        vol_shift=sum(x*x for x in z[-6:])*len(z)>12*sse)


def solve(p):
    if not admissible(p):raise ValueError("invalid risk lab payload")
    return paired(p["rows"]) if p["task"]=="paired" else regime(p["rows"])


def valid(kind,p,result):
    return (kind==KIND and admissible(p) and isinstance(result,dict)
        and json.dumps(result,sort_keys=True)==json.dumps(solve(p),sort_keys=True))

