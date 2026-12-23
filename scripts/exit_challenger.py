"""Preregister one paper exit challenger. No execution capability or broker connection."""
from contextlib import closing
from decimal import Decimal as D
from hashlib import sha256
import json
from pathlib import Path
import statistics
import time

from backend.station import read, fingerprint
from scripts.compute_campaign import evaluate, metrics

POLICY=dict(version=1,model="net_take_next_mark",trigger_bps=50,delay_s=2,timeout_s=15,
            extra_stress_bps=10,valuation="position_net_usd_before_electricity",
            single_lot=True,reenter_before_control=False,automatic_promotion=False,
            calibration_cases=0,old_episodes_eligible=False)


def program():
    return sha256(Path(__file__).read_bytes()).hexdigest()


def register(root,path):
    # No backdating and no overwrites. Cases straddling the seal are ineligible.
    snap=evaluate(root)
    if snap["open_positions"] or snap["halted"]:
        raise ValueError("flat operational paper ledger required")
    protocol=dict(policy=POLICY,epoch=snap["epoch"],code=program(),registered=time.time(),
                  after_cycle=snap["cycle"],old_fills=snap["verified"]["fills"])
    with Path(path).open("x",encoding="utf-8") as f:
        json.dump(dict(protocol=protocol,sha=fingerprint(protocol)),f,sort_keys=True,allow_nan=False)
    return protocol


def paired(episode,marks):
    """Take the first available *subsequent* valuation, even if the signal reverses."""
    amount=D(str(episode["cost_usd"]))
    realized=D(str(episode["net_usd"]))
    hurdle=amount*D(POLICY["trigger_bps"])/10000
    previous=episode["start"]
    signal=None
    rows=[]
    for t,basis,pnl in marks:
        value=D(pnl)
        if not previous<t<=episode["end"] or D(basis)!=amount or not value.is_finite():
            raise ValueError("mark chronology or position mismatch")
        previous=t
        rows.append((t,value))
    for t,value in rows:
        if signal is None:
            if value>=hurdle:
                signal=t
            continue
        if t-signal>POLICY["timeout_s"]:
            break
        if t-signal>=POLICY["delay_s"] and t<episode["end"]:
            stressed=value-amount*D(POLICY["extra_stress_bps"])/10000
            return dict(action="early_mark",signal=signal,mark=t,net=float(value),
                        stress=float(stressed),advantage=float(value-realized))
    return dict(action="expired_or_superseded" if signal else "no_signal",signal=signal,mark=None,
                net=float(realized),stress=float(realized),advantage=0.)


def report(root,path):
    seal=json.loads(Path(path).read_bytes())
    policy=seal["protocol"]
    if (seal["sha"]!=fingerprint(policy) or policy["code"]!=program()
            or policy["policy"]!=POLICY or policy["registered"]>time.time()):
        raise ValueError("protocol mismatch")
    snap=evaluate(root,policy["registered"],policy["epoch"])
    comparisons=[]
    excluded=0
    with closing(read(root,"paper_v2.sqlite3")) as db:
        for ep in snap["episodes"]:
            if ep["start"]<=policy["registered"] or not ep["automatic"]:
                continue
            if len(ep["receipts"])!=2:
                excluded+=1
                continue
            raw=db.execute("SELECT receipt FROM native_order_fills WHERE digest=?",(ep["receipts"][0],)).fetchone()
            buy=json.loads(raw[0])
            if (buy["fill"]["side"]!="buy" or buy["at"]!=ep["start"] or
                    buy["fill"]["market"]!=ep["market"] or fingerprint(buy)!=ep["receipts"][0]):
                raise ValueError("entry mismatch")
            marks=db.execute("""SELECT checked,basis_usd,profit_usd FROM native_exit_marks
                          WHERE receipt=? AND checked>? AND checked<=? ORDER BY checked""",
                          (buy["request_id"],ep["start"],ep["end"])).fetchall()
            if not marks:
                excluded+=1
                continue
            comparisons.append(dict(market=ep["market"],start=ep["start"],end=ep["end"],
                    receipt=ep["receipts"][0],marks=len(marks),marks_sha=fingerprint(marks),
                    control=ep["net_usd"],**paired(ep,marks)))
    advantages=[row["advantage"] for row in comparisons]
    return dict(seal=seal,read_only=True,paper=True,as_of=snap["at"],authority=False,
            excluded=excluded,closed=comparisons,unsettled=len(snap["open_positions"]),
            early=sum(x["action"]=="early_mark" for x in comparisons),
            control=metrics([x["control"] for x in comparisons]),early_exit=metrics([x["net"] for x in comparisons]),
            stressed=metrics([x["stress"] for x in comparisons]),cash=0,
            marginal_usd=round(sum(advantages),6),median_usd=statistics.median(advantages) if advantages else None)


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("register","report"))
    parser.add_argument("seal",type=Path)
    parser.add_argument("--root",type=Path,default=Path("data/qunbit-v02"))
    a=parser.parse_args()
    result=(register if a.action=="register" else report)(a.root,a.seal)
    print(json.dumps(result,sort_keys=True,allow_nan=False))

