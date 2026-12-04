"""Read-only, prospective comparison of direction within the published hourly spot ranking."""

import argparse
import inspect
import json
import time
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path

from backend.verdicts import readonly
from market_replay import rank_forward as rank

START = int(datetime.fromisoformat("2026-12-03T19:00:00+00:00").timestamp())
HOURS, HOUR = 168, 3600
END = START + HOURS * HOUR
REVIEW = END + 420 + 60 + 60
PLAN_HASH_LF = "89c3b181daf7623cab24b74e5778d9f16b9d56584024fb162178f19169313049"
PLAN_HASH_CRLF = "40ed32c17f35d30cff16e832f52d0e750386bec825130dc329ebe78a0d74ded6"
PROTOCOL_HASH = "2e64cbc221f86d890b1a4a1963e26da8071af43d9c6455319835315dc4abc019"
VALUATION_HASH = "4631479da98799677bf191391588660c3dcbdcf2e91018a5d665716fb34fe73f"
RULES = rank.ROOT / "docs" / "RANK_DIRECCION.md"


def valuation_hash():
    functions = (rank.amount_step, rank.value, rank.adjudicate, rank.performance)
    source = "\n".join(inspect.getsource(f) for f in functions)
    return rank.fingerprint(source.replace("\r\n", "\n").encode("utf-8"))


def arm(plan, captures, intent, due):
    entries = rank.adjudicate(plan, "entry", captures["entry"], intent)
    exits = rank.adjudicate(plan, "exit", captures["exit"], due, entries)
    score = rank.performance(plan, entries, exits)
    spent = sum(
        (D(e["cash_chf"]) for key, e in entries.items() if key != "btc" and e["status"] == "valued"),
        D(0),
    )
    return entries, exits, {
        "entries": score["entries"],
        "round_trips": score["exits"],
        "spent_chf": str(spent),
        "missing_exit_slots": score["missing_exits"],
        "final_chf": score["rank_final_chf"],
        "btc_final_chf": score["btc_final_chf"],
    }


def evaluate_hour(db, row):
    slot, intent, due = row["slot"], row["intent"], row["due"]
    plan = json.loads(row["plan"])
    if (
        plan["protocol"] != rank.PROTOCOL
        or plan["protocol_sha256"] not in (PLAN_HASH_LF, PLAN_HASH_CRLF)
        or not slot <= plan["observed_at"] <= intent <= slot + 420
        or len(plan["selection"]) > 10
    ):
        return {"status": "incompatible_plan"}
    captures = {"entry": [], "exit": []}
    for phase, sample in db.execute(
        "SELECT phase,sample FROM captures WHERE slot=? ORDER BY phase,attempt", (slot,)
    ):
        captures[phase].append(json.loads(sample))
    entries, exits, control = arm(plan, captures, intent, due)
    expected_due = max((e["at"] for e in entries.values() if e["status"] == "valued"), default=intent) + HOUR
    if expected_due != due or entries != json.loads(row["entry"]) or exits != json.loads(row["exit"]):
        return {"status": "control_receipt_mismatch"}

    selected = [(i, p) for i, p in enumerate(plan["selection"], 1) if p["research_signal"] == "buy"]
    filtered_plan = dict(plan, selection=[p for _, p in selected])
    _, _, filtered = arm(filtered_plan, captures, intent, due)
    # Internal replay enumerates its own compact portfolio. Restore the published rank for reporting.
    slot_map = {"rank" + str(i): "rank" + str(old) for i, (old, _) in enumerate(selected, 1)}
    filtered["missing_exit_slots"] = [slot_map[key] for key in filtered["missing_exit_slots"]]
    paired = control["final_chf"] is not None and filtered["final_chf"] is not None
    return {
        "status": "paired" if paired else "unvalued_open_position",
        "snapshot_sha256": plan["snapshot_sha256"],
        "buy_ranks": [i for i, _ in selected],
        "control": control,
        "buy_only": filtered,
        "difference_chf": str(D(filtered["final_chf"]) - D(control["final_chf"])) if paired else None,
    }


def mean(values):
    return str(sum(values, D(0)) / len(values)) if values else None


def economics(hours):
    paired = [r for r in hours if r["status"] == "paired"]
    complete = len(paired) == HOURS
    differences = [D(r["difference_chf"]) for r in paired]
    net = [D(r["buy_only"]["final_chf"]) - rank.CAPITAL for r in paired]
    blocks, omitted = [], []
    for day in range(HOURS // 24):
        group = [D(r["difference_chf"]) for r in paired if (r["slot"] - START) // (24 * HOUR) == day]
        blocks.append({"day": day + 1, "pairs": len(group), "mean_difference_chf": mean(group)})
        if complete:
            omitted.append((sum(differences) - sum(group)) / (HOURS - len(group)))
    decision = "indeterminate_coverage"
    if complete:
        if sum(differences) <= 0 or sum(net) <= 0:
            decision = "reject_in_this_window"
        elif min(omitted) > 0 and any(r["buy_only"]["round_trips"] for r in paired):
            decision = "independent_replication_warranted"
        else:
            decision = "insufficient_evidence"
    comparison = {}
    for name in ("control", "buy_only"):
        observed = [r[name] for r in hours if name in r]
        results = [r[name] for r in paired]
        btc = [D(v["final_chf"]) - D(v["btc_final_chf"]) for v in results if v["btc_final_chf"] is not None]
        profits = [D(v["final_chf"]) - rank.CAPITAL for v in results]
        comparison[name] = {
            "replayed_hours": len(observed),
            "documented_entries": sum(v["entries"] for v in observed),
            "round_trips": sum(v["round_trips"] for v in observed),
            "missing_exits": sum(len(v["missing_exit_slots"]) for v in observed),
            "mean_spent_chf_paired": mean([D(v["spent_chf"]) for v in results]),
            "mean_net_chf_paired": mean(profits),
            "worst_net_chf_paired": str(min(profits)) if profits else None,
            "btc_pairs": len(btc),
            "mean_minus_btc_chf": mean(btc),
        }
    return {
        "decision": decision,
        "paired_hours": len(paired),
        "mean_difference_chf": mean(differences),
        "arms": comparison,
        "days": blocks,
        "leave_one_day_out_mean_chf": [str(min(omitted)), str(max(omitted))] if omitted else None,
    }


def report(db, now=None):
    current_time = time.time()
    now = current_time if now is None else min(current_time, now)
    closed = now >= REVIEW
    protocol_hash = rank.fingerprint(RULES.read_text(encoding="utf-8").encode("utf-8"))
    if protocol_hash != PROTOCOL_HASH:
        raise ValueError("El protocolo difiere del registrado. Recupera la revisión del ensayo.")
    digest = valuation_hash()
    if digest != VALUATION_HASH or (rank.CAPITAL, rank.STAKE, rank.SLIP, rank.HORIZON) != (
        1000, 100, D(".0005"), HOUR
    ):
        raise ValueError("La versión del valorador difiere de la registrada. Recupera la revisión del ensayo.")
    columns = "slot, result IS NOT NULL AS finished"
    if closed:
        columns += ", intent, plan, entry, due, exit"
    rows = {
        r["slot"]: r
        for r in db.execute(
            f"SELECT {columns} FROM cohorts WHERE slot>=? AND slot<? AND intent<=?",
            (START, END, now),
        )
    }
    hours = []
    for slot in range(START, END, HOUR):
        row = rows.get(slot)
        if row is None:
            result = {"status": "absent" if now > slot + 420 else "upcoming"}
        elif not row["finished"]:
            result = {"status": "unfinished"}
        elif not closed:
            result = {"status": "sealed"}
        else:
            try:
                result = evaluate_hour(db, row)
            except (ValueError, KeyError, TypeError, ArithmeticError, IndexError):
                result = {"status": "invalid_record"}
        hours.append(result | {"slot": slot, "utc_slot": rank.stamp(slot)})
    counts = {}
    for r in hours:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {
        "experiment": "rank-direction-168h-v1",
        "protocol_sha256": protocol_hash,
        "valuation_sha256": digest,
        "start_utc": rank.stamp(START),
        "end_exclusive_utc": rank.stamp(END),
        "review_utc": rank.stamp(REVIEW),
        "planned_hours": HOURS,
        "coverage": counts,
        "economics": economics(hours) if closed else None,
        "hours": hours if closed else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/rank-forward.sqlite3"))
    args = parser.parse_args()
    with closing(readonly(args.db)) as db:
        print(json.dumps(report(db), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
