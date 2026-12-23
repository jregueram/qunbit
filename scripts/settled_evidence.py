"""Read-only replay of actual paper orders, decision evidence and separate 15m research cases."""
from contextlib import closing
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3

from backend.station import read, fingerprint
from learning import paired15
from scripts import paired_archive
from paper_trading.native_position_protection import confirmed


def require(condition,reason):
    if not condition:
        raise ValueError(reason)


def bind(fill,decision,seq,sha):
    """Both ends must be permitted by the same timely owner authorization."""
    side=fill["fill"]["side"]
    auth=decision["native_authorization"]
    c=decision["pretrade_consensus"]
    require(sha==fingerprint(decision) and auth["account_scope"]=="owner"
        and auth["intent_sha256"]==fill["intent_sha256"]==fingerprint(auth["intent"])
        and auth["intent"]["epoch_sha256"]==fill["epoch_sha256"]
        and decision["market"]==fill["fill"]["market"] and decision["side"]==side
        and decision["action"]=="pass" and decision["at"]<=fill["at"]
        and c["request_id"]==fill["request_id"] and c["seq"]==seq
        and c["hp_opinion"]=="PASS" and c["status"]=="timely"
        and c["started"]<=c["finished"]<=fill["at"]<c["expires"],"unbound order decision")
    f=decision["evidence"].get("native_forecast") or {}
    p=decision["evidence"].get("position_protection") or {}
    pick=f.get("selected") or {}
    return dict(at=fill["at"],side=side,market=decision["market"],decision_sha=sha,
        physical_references=len(decision.get("physical") or ()),method=f.get("model_method"),
        cycle=f.get("signal_cycle"),rule=pick.get("rule") or p.get("trigger") or decision.get("rule"),
        expected_pct=pick.get("forecast_mean_pct"),roundtrip_pct=pick.get("roundtrip_cost_pct"),
        after_reserve_fraction=(f.get("allocation_trace") or {}).get("after_reserve_fraction"),
        price=fill["fill"]["price"],quantity=fill["fill"]["quantity"])


def comparison(db,row,cutoff):
    """A separate 10-quote-unit observation, never substitute it for the actual sale."""
    case=db.execute("""SELECT * FROM paired15 WHERE market=? AND cycle=? AND reread=0""",
                    (row["market"],row["cycle"])).fetchone()
    if not case:
        return dict(state="no_link")
    case=dict(case)
    if cutoff < case["due"]+paired15.MAX_LAG:
        return dict(state="pending")
    case["entry"]=paired15.unpack(case["entry"],case["commitment"])
    if case["outcome"] is None:
        return dict(state="unpriced",reason=case["reason"])
    case["outcome"]=paired15.unpack(case["outcome"],case["digest"])
    paired_archive.replay(case,case["entered"],cutoff)
    entry=case["entry"]
    return dict(state="priced",currency=case["currency"],spent=entry["spent"],
        entered=case["entered"],frozen=entry["frozen_at"],measured=case["measured"],
        sealed_before_buy=entry["frozen_at"]<=row["at"],source=case["outcome"]["source"],
        pnl_micro_by_arm=dict(zip(paired15.NAMES,case["outcome"]["pnl"])),
        commitment=case["commitment"],digest=case["digest"])


def report(root,campaign):
    root=Path(root)
    rows=[]
    with closing(read(root,"paper_v2.sqlite3")) as book,closing(read(root,"qwen-final.sqlite3")) as journal, \
         closing(read(root,paired15.FILE)) as paired:
        paired.row_factory=sqlite3.Row
        for episode in campaign["episodes"]:
            if not episode["automatic"]:
                continue
            details=[]
            for sha in episode["receipts"]:
                raw,seq,sig=book.execute("""SELECT f.receipt,l.source_seq,l.decision_sha
                    FROM native_order_fills f JOIN native_order_lifecycle l
                    ON l.ticket_id=f.ticket_id AND l.request_id=f.request_id WHERE f.digest=?""",(sha,)).fetchone()
                fill=json.loads(raw)
                require(fingerprint(fill)==sha and fill["epoch_sha256"]==campaign["epoch"]
                        and episode["market"]==fill["fill"]["market"],"unbound episode")
                decision=json.loads(journal.execute("SELECT body FROM decisions WHERE id=?",
                                                    (fill["request_id"],)).fetchone()[0])
                row=bind(fill,decision,seq,sig)
                if row["side"]=="buy":
                    row["separate_shadow"]=comparison(paired,row,campaign["at"])
                    observed=book.execute("""SELECT checked,profit_usd FROM native_exit_marks WHERE
                        receipt=? AND checked BETWEEN ? AND ? ORDER BY checked""",
                        (fill["request_id"],row["at"],episode["end"])).fetchall()
                    if observed:
                        row["marks"]=dict(n=len(observed),initial_usd=observed[0][1],
                            highest_usd=str(max(D(x[1]) for x in observed)))
                if row["rule"]=="confirmed_net_loss":
                    p=decision["evidence"]["position_protection"]
                    marks=[book.execute("""SELECT checked,units,basis_usd,profit_usd FROM native_exit_marks
                            WHERE receipt=? AND checked=?""",(p["receipt"],p[k])).fetchone()
                           for k in ("previous_at","checked")]
                    require(all(marks) and confirmed(*marks) and marks[1][0]<=row["at"]
                        and D(marks[1][3])==D(p["net_pnl_usd"]) and D(marks[0][3])==D(p["previous_pnl_usd"]),
                        "unbound loss confirmation")
                    row["loss_pair_usd"]=[z[3] for z in marks]
                details.append(row)
            rows.append(dict(market=episode["market"],cost_usd=episode["cost_usd"],
                net_usd=episode["net_usd"],new=episode["start"]>=campaign["since"],
                duration_seconds=round(episode["end"]-episode["start"],3),orders=details))
    return dict(verified_at=campaign["at"],paper_only=True,closed=rows)

