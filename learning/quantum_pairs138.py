"""Shadow signals from the same IBM batch. No writer or order interface."""
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from agents.quantum_allocation import LEGACY_TARGETS
from learning.intraday_report import result, STEP


def compare(db, epoch, sample, receipt, now):
    """First eligible probe, including failures. Do not select on future results."""
    cpu = receipt["classical_optima"]
    qpu = receipt["physical_mode"]
    if len(cpu) != 1 or qpu is None:
        return {"state": "tie"}
    if any(type(x) is not int or not 0 <= x < len(LEGACY_TARGETS) for x in (cpu[0], qpu)):
        return {"state": "invalid"}
    seen = sample["received"]
    expires = sample["last_close"] + STEP
    pair = dict(market=sample["market"], backend=sample["backend"], received=seen,
                input_hash=sample["input_hash"], cpu_target=LEGACY_TARGETS[cpu[0]],
                qpu_target=LEGACY_TARGETS[qpu])
    if not sample["last_close"] <= sample["known"] <= sample["formed"] <= seen < expires:
        return dict(pair, state="late")
    rows = db.execute("""
        SELECT decided,entry,state,measured,json_extract(outcome,'$.received'),
               json_extract(outcome,'$.quantity'),json_extract(outcome,'$.net_profit')
        FROM probes WHERE epoch=? AND state IN ('measured','pending','expired',
          'entry_unavailable','exit_depth_unavailable','exit_below_minimum')
          AND due>=? AND due<? AND market=? AND decided>=? AND decided<?
          AND due=decided+? ORDER BY decided,cycle
        """, (epoch, seen+STEP, expires+STEP, sample["market"], seen, min(now,expires), STEP))
    for at, raw, *values in rows:
        entry = json.loads(raw)
        if not seen <= entry.get("seen", -1) <= at or entry.get("at") != at:
            continue
        if entry.get("size_basis") != "ten_quote_units":
            return dict(pair, state="nonstandard_size")
        if not entry.get("levels"):
            return dict(pair, state="no_entry")
        if any(not seen <= level["at"] <= at for level in entry["levels"]):
            continue
        state, bps = result(entry, at, *values, now)
        if state != "measured" or Decimal(entry["cost"]) <= 0:
            return dict(pair, state=state if state != "measured" else "invalid")
        # Fixed notional, each solver either enters and exits or holds cash.
        return dict(pair, state=state, entry=at, exit=values[2], currency=entry["currency"],
                    cpu_net_bps=float(bps) if pair["cpu_target"] else 0.,
                    qpu_net_bps=float(bps) if pair["qpu_target"] else 0.)
    return dict(pair, state="no_matching_probe" if now >= expires else "pending")


def summary(directory, db, epoch, start, now):
    path = Path(directory) / "qpu-market-pool" / "market.sqlite3"
    report = dict(protocol="paired_fixed_ticket_138", order_authority=False, pairs=[])
    if not path.is_file():
        return dict(report, status="no_database")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.2)) as src:
        batches = src.execute("""
            SELECT j.backend,j.received,s.formed,s.candidates,j.result
            FROM jobs j JOIN screens s USING(slot)
            WHERE j.state='completed' AND j.received BETWEEN ? AND ?
            ORDER BY j.received DESC LIMIT 8
        """, (start, now)).fetchall()
    seen = set()
    for backend, received, formed, candidates, receipts in batches:
        inputs = {x["input_hash"]: x for x in json.loads(candidates)}
        for item in json.loads(receipts):
            sample = inputs.get(item["input_hash"])
            if not sample or sample["market"] != item["market"] or item["input_hash"] in seen:
                continue
            seen.add(item["input_hash"])
            sample.update(backend=backend, received=received, formed=formed)
            report["pairs"].append(compare(db, epoch, sample, item, now))
    return dict(report, status="observed" if seen else "no_batch")
