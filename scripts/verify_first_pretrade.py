"""Capture the first post-deployment automatic receipt and both Android acknowledgements."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time
from backend.qwen_activity import activity

root = Path("data/qunbit-v02")
after = datetime.fromisoformat("2026-12-04T21:07:06+01:00").timestamp()
report = Path("data/weekly-operations-20261204/first-pretrade.json")
roster = json.loads((root / "qwen-pretrade.json").read_bytes())

def connect(name):
    return sqlite3.connect((root / name).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)

def inspect():
    with closing(connect("paper_v2.sqlite3")) as db:
        fill = db.execute("""SELECT * FROM (
            SELECT 'market-'||rowid AS id,at,market_key,side,gross,fee,
            json_extract(receipt,'$.committee.qwen_final') AS policy, NULL AS cycle FROM market_fills
            WHERE origin='automatic' AND at>=? UNION ALL
            SELECT 'wallet-'||id,at,asset,side,gross,fee,NULL,cycle FROM fills WHERE at>=?
            ) ORDER BY at LIMIT 1""",(after,after)).fetchone()
    if not fill:
        return None
    rid, at, market, side, gross, fee, raw, cycle = fill
    if raw is None:
        with closing(connect("qwen-final.sqlite3")) as db:
            row=db.execute("SELECT body FROM decisions WHERE id=? AND at=?",(f"core/{market}/{cycle}/{side}",at)).fetchone()
            raw=row[0] if row else "{}"
    proof=json.loads(raw).get("pretrade_consensus",{})
    votes=proof.get("votes",[])
    start=proof.get("started",0)
    valid=(proof.get("status")=="timely" and proof.get("hp_opinion")=="PASS"
           and proof.get("hp_vote") in ("WAIT","PASS") and proof.get("hp_vote_finished",float("inf"))<=start
           and {v["device"] for v in votes}==set(roster["devices"])
           and all(v["received"]<=start for v in votes) and start<=proof["finished"]<=at<proof["expires"])
    with closing(connect("qwen-devices.sqlite3")) as db:
        displayed={d[-6:]:t for d,t in db.execute("SELECT device,at FROM widget_receipts WHERE owner=? AND receipt=?",(roster["owner"],rid))}
    text=next((x for x in activity(root,{})["latest_trades"] if x["id"]==rid),None)
    return dict(receipt=rid,at=at,market=market,side=side,gross_cents=gross,fee_cents=fee,
                chronological_proof=valid,consensus=proof,android_displayed=displayed,widget=text)

while True:
    try:
        evidence=inspect()
        if evidence:
            old=json.loads(report.read_bytes()) if report.exists() else {}
            if not evidence["widget"]:evidence["widget"]=old.get("widget")
            if evidence!=old:
                tmp=report.with_suffix(".tmp")
                tmp.write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding="utf-8")
                tmp.replace(report)
            if not evidence["chronological_proof"] or all(d[-6:] in evidence["android_displayed"] for d in roster["devices"]):
                break
    except sqlite3.OperationalError:
        pass
    time.sleep(20)
