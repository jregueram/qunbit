"""Read paper decisions that used a matching physical Belenos receipt."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from backend.verdicts import epoch, quantity, readonly


def latest_measurement(db, now, provider=None):
    source = "provider_results WHERE provider=?" if provider else "results WHERE backend='qpu:belenos'"
    row = db.execute(
        f"""SELECT instrument,side,received,expires,job_id,quality FROM {source}
           AND received<=? ORDER BY received DESC LIMIT 1""",
        (provider, now) if provider else (now,),
    ).fetchone()
    if not row or row["side"] not in ("buy", "sell"):
        return None
    try:
        quality = json.loads(row["quality"])
        received, expires = epoch(row["received"]), epoch(row["expires"])
        return dict(
            instrument=row["instrument"], side=row["side"], received=received,
            expires=expires, job_id=row["job_id"], accepted=quality.get("accepted") is True,
            expired=now >= expires,
        )
    except (ValueError, AttributeError, TypeError):
        return None


def verified_decision(live, row, provider=None):
    source = "provider_results WHERE provider=? AND backend=?" if provider else "results WHERE backend='qpu:belenos'"
    receipt = live.execute(
        f"""SELECT received,expires,quality FROM {source}
           AND job_id=? AND instrument=? AND side=? AND input_hash=?""",
        ((provider, row["backend"]) if provider else ())
        + tuple(row[key] for key in ("job_id", "instrument", "side", "input_hash")),
    ).fetchone()
    if not receipt or row["side"] not in ("buy", "sell"):
        return None
    try:
        quality = json.loads(receipt["quality"])
        at = epoch(row["evaluated"])
        received = epoch(receipt["received"])
        expires = min(epoch(receipt["expires"]), epoch(row["expires"]))
        if quality.get("accepted") is not True or not received <= at < expires:
            return None
    except (ValueError, AttributeError, TypeError):
        return None
    before, after = quantity(row["before_qty"]), quantity(row["after_qty"])
    if before is None or after is None:
        return None
    outcomes = {
        "misma_cantidad": before == after,
        ("veto_qpu" if provider else "veto_belenos"): before > 0 and after == 0,
        "cantidad_reducida": before > after > 0,
    }
    if not outcomes.get(row["outcome"]):
        return None
    return dict(
        job_id=row["job_id"], instrument=row["instrument"], side=row["side"],
        evaluated=at, before_qty=row["before_qty"], after_qty=row["after_qty"],
        outcome=row["outcome"], order_id=row["order_id"], received=received,
        expires=expires, changed=before != after,
    )


def summary(directory, now, provider=None):
    root = Path(directory)
    latest = changed = reading = None
    try:
        with closing(readonly(root / "belenos-live.sqlite3")) as live:
            reading = latest_measurement(live, now, provider)
            for name in ("paper_v2.sqlite3", "universe-strategy.sqlite3"):
                try:
                    with closing(readonly(root / name)) as db:
                        source = "provider_qpu_decisions WHERE provider=? AND" if provider else "belenos_decisions WHERE"
                        extra = ",backend" if provider else ""
                        decisions = db.execute(
                            f"""SELECT job_id,instrument,side,input_hash,evaluated,expires,
                                      before_qty,after_qty,outcome,order_id{extra}
                               FROM {source} evaluated<=? ORDER BY evaluated DESC""",
                            (provider, now) if provider else (now,),
                        )
                        for decision in decisions:
                            if changed and decision["evaluated"] <= changed["evaluated"]:
                                break
                            row = verified_decision(live, decision, provider)
                            if row is None:
                                continue
                            if latest is None or latest["evaluated"] < row["evaluated"]:
                                latest = row
                            if row["changed"]:
                                changed = row
                except (sqlite3.Error, OSError):
                    continue
    except (sqlite3.Error, OSError):
        pass
    return {"latest": latest, "latest_change": changed, "measurement": reading}
