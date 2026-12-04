"""Replay the frozen submission-margin rule against historical intraday IBM jobs."""

import argparse
import json
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from backend.verdicts import epoch, readonly
from engines.quantum import strategic
from market_replay.qpu_receipt_trace import instant, report as receipt_trace
from paper_trading.v2_market import BAR_SECONDS, stamp


START = instant("2026-12-03T00:00:00+01:00")
END = instant("2026-12-03T20:25:00+01:00")
DOCS = Path(__file__).resolve().parents[1] / "docs"
PROTOCOL_SHA256 = "1fb38ce63742f806a5fc84169c0da068469f5b4319cab99096da5fe5975af865"


def admission(history, submitted, next_close):
    # Only arrival events strictly before submission can enter the percentile.
    recent = sorted(((r["completed"], r["job_id"], r["completed"]-r["created"]) for r in history
                     if r["completed"] is not None and r["created"] < r["completed"] < submitted))[-20:]
    margin = next_close - submitted
    result = dict(previous_jobs=[row[1] for row in recent], previous_count=len(recent), estimated_latency_s=None,
                  seconds_to_close=margin, seconds_to_nominal_deadline=margin+30,
                  defer_at_close=False, defer_at_nominal_deadline=False)
    if len(recent) >= 5:
        rank = (9 * len(recent) + 9) // 10
        estimate = sorted(row[2] for row in recent)[rank-1]
        result.update(estimated_latency_s=estimate, defer_at_close=estimate >= margin,
                      defer_at_nominal_deadline=estimate >= margin+30)
    return result


def summarize(rows):
    received = [r for r in rows if r["received_utc"] is not None]
    quota = [r["used_qpu_s"] for r in received if r["used_qpu_s"] is not None]
    tested = [r for r in received if r["estimated_latency_s"] is not None]
    return dict(jobs=len(rows), circuits_submitted=sum(r["circuits"] for r in rows), receipts=len(received),
                receipts_before_close=sum(r["received_before_close"] for r in received),
                receipts_before_nominal_deadline=sum(r["received_before_nominal_deadline"] for r in received),
                beyond_latency_estimate=sum(r["actual_latency_s"] > r["estimated_latency_s"] for r in tested),
                jobs_with_latency_estimate_and_receipt=len(tested), jobs_with_quota=len(quota),
                historical_qpu_seconds=sum(quota),
                quality_accepted_circuits=sum(r["quality_accepted"] for r in rows),
                accepted_in_nominal_window=sum(r["accepted_in_nominal_window"] for r in rows),
                jobs_with_accepted_circuit=sum(r["quality_accepted"] > 0 for r in rows),
                scanner_evidenced_circuits=sum(r["scanner_evidence"] for r in rows),
                legacy_veto_circuits=sum(r["legacy_veto"] for r in rows),
                hash_verified_veto_circuits=sum(r["hash_verified_veto"] for r in rows),
                attributed_fill_circuits=sum(r["ledger_fill"] for r in rows))


def evaluate(directory):
    with closing(readonly(Path(directory) / "qpu-evidence.sqlite3")) as db:
        records = db.execute("""SELECT job_id,created,completed,status,specs,used_seconds FROM jobs
                        WHERE job_id IS NOT NULL AND created<? ORDER BY created,job_id""", (END,))
        jobs = []
        excluded = 0
        for row in records:
            job = dict(row)
            job["specs"] = json.loads(job["specs"])
            if strategic.SYMBOL in job["specs"]:
                excluded += START <= job["created"]
                continue
            jobs.append(job)
    trace = receipt_trace(directory, START, END, DOCS/"QPU_DECISION_AUDIT.json", DOCS/"QPU_TRAZA_ACN1_20261203.json")
    by_job = defaultdict(list)
    for t in trace["traces"]:
        by_job[t["job"]].append(t)
    completed_history = [j for j in jobs if j["status"] in ("completed","expired")]
    rows = []
    for job in jobs:
        if job["created"] < START:
            continue
        next_close = min(epoch(s["last_close_utc"]) for s in job["specs"].values()) + BAR_SECONDS
        prediction = admission(completed_history,job["created"],next_close)
        measurements = by_job[job["job_id"]]
        received = job["completed"] if job["completed"] is not None and job["completed"] < END else None
        rows.append(dict(job=job["job_id"], submitted_utc=stamp(job["created"]), next_close_utc=stamp(next_close),
                         circuits=len(job["specs"]), **prediction, received_utc=stamp(received) if received else None,
                         actual_latency_s=received-job["created"] if received else None,
                         received_before_close=received < next_close if received else None,
                         received_before_nominal_deadline=received < next_close+30 if received else None,
                         used_qpu_s=job["used_seconds"] if received else None,
                         quality_accepted=sum(m["accepted"] for m in measurements),
                         accepted_in_nominal_window=sum(m["accepted"] and m["remaining_on_receipt_s"]>0 for m in measurements),
                         scanner_evidence=sum("scanner_record" in m["stages"] for m in measurements),
                         legacy_veto=sum("legacy_veto_reported" in m["stages"] for m in measurements),
                         hash_verified_veto=sum("zero_target_veto" in m["stages"] for m in measurements),
                         ledger_fill=sum("ledger_fill" in m["stages"] for m in measurements)))
    return dict(protocol_sha256=PROTOCOL_SHA256, from_utc=stamp(START), until_exclusive_utc=stamp(END),
                excluded_weekly=excluded, historical=summarize(rows),
                insufficient_history=summarize([r for r in rows if r["estimated_latency_s"] is None]),
                deferred_close=summarize([r for r in rows if r["defer_at_close"]]),
                deferred_nominal=summarize([r for r in rows if r["defer_at_nominal_deadline"]]),
                additionally_deferred_by_close=summarize([r for r in rows if r["defer_at_close"]
                                                          and not r["defer_at_nominal_deadline"]]),
                kept_at_close=summarize([r for r in rows if not r["defer_at_close"]]), jobs=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=Path("data/qunbit-v02"))
    args = parser.parse_args()
    print(json.dumps(evaluate(args.data),ensure_ascii=False,indent=2))
