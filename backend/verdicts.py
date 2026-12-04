"""Vista de sólo lectura de mediciones físicas y sus efectos registrados en el motor."""

from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import sqlite3
import threading
import time

from engines.quantum.physical import Physical
from paper_trading.v2_market import PAIRS, stamp


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def epoch(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value).timestamp()
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Fecha del recibo no válida")
    return value


def quantity(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number >= 0 else None
    except InvalidOperation:
        return None


def effect_rank(row):
    if not row["same_input"]:
        return 0
    if row["order_id"]:
        return 4
    before = quantity(row["quantity_before_qpu"])
    after = quantity(row["quantity_after_qpu"])
    if (
        row["side"] == "buy"
        and row["target_pct"] == 0
        and before
        and row["outcome"] == "qpu_objetivo_cero"
    ):
        return 3
    if before and after is not None and after < before:
        return 2
    return 1


class PhysicalVerdicts:
    """Keep ledger reads bounded on dashboard polling. All trading permissions stay in the engine."""

    def __init__(self, directory, *, clock=time.time, interval=3):
        self.directory = Path(directory)
        self.clock = clock
        self.interval = interval
        self.lock = threading.Lock()
        self.next_read = 0.0
        self.jobs_revision = None
        self.observed = {}
        self.rows = []

    def _measurements(self, db):
        revision = tuple(
            db.execute("""SELECT count(*),max(completed),max(rowid) FROM jobs
            WHERE status IN ('completed','expired') AND completed IS NOT NULL AND job_id IS NOT NULL""").fetchone()
        )
        if revision == self.jobs_revision:
            return
        clean = {}
        for record in db.execute("""SELECT * FROM jobs WHERE status IN ('completed','expired') AND completed IS NOT NULL
                                    AND job_id IS NOT NULL ORDER BY completed DESC,rowid DESC LIMIT 96"""):
            try:
                # The worker marks validated hardware that arrives after its deadline
                # expired. Its histogram still describes a historical measurement.
                src = dict(record)
                src.setdefault("provider_finished", None)
                src.setdefault("used_seconds", None)
                if not src["backend"] or not src["counts"]:
                    continue
                src["status"] = "completed"
                view = Physical._view(src)
                if not view["physical"]:
                    continue
                known = epoch(view["known_at"])
                for asset, proof in view["valid_assets"].items():
                    if ":" in asset:
                        key = asset
                    elif asset in PAIRS:
                        key = "kraken:" + PAIRS[asset]
                    else:
                        continue
                    if not proof["accepted"]:
                        continue
                    clean[(view["job_id"], key)] = dict(
                        market_key=key,
                        job_id=view["job_id"],
                        backend=view["backend"],
                        known_at=known,
                        expires_at=epoch(proof["expires"]),
                        at=known,
                        target_pct=proof["target_pct"],
                        same_input=False,
                        accepted=True,
                        side=None,
                        outcome="lectura_fisica",
                        order_id=None,
                        quantity_before_qpu=None,
                        quantity_after_qpu=None,
                    )
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                StopIteration,
                OverflowError,
            ):
                continue
        self.jobs_revision = revision
        self.observed = clean

    def _confirmed_order(self, receipt_id, original):
        if not isinstance(receipt_id, str) or not 1 <= len(receipt_id) <= 150:
            return None
        try:
            with closing(readonly(self.directory / "paper_v2.sqlite3")) as db:
                row = db.execute(
                    "SELECT receipt FROM market_fills WHERE request_id=? AND market_key=? AND origin='automatic'",
                    (receipt_id, original["market_key"]),
                ).fetchone()
                if row:
                    receipt = json.loads(row[0])
                    if (receipt.get("quantum") or {}).get("job_id") == original[
                        "job_id"
                    ]:
                        return receipt.get("order_id")
        except sqlite3.Error, OSError, ValueError, TypeError:
            pass
        return None

    def _effects(self):
        results = self.observed.copy()
        if not results:
            return results
        ids = tuple(dict.fromkeys(key[0] for key in results))
        params = ",".join("?" for _ in ids)
        try:
            with closing(readonly(self.directory / "universe-strategy.sqlite3")) as db:
                query = f"SELECT job,market,side,outcome,first_at,last_at,payload FROM physical_decisions WHERE job IN ({params})"
                for r in db.execute(query, ids):
                    pair = r["job"], r["market"]
                    original = self.observed.get(pair)
                    if not original:
                        continue
                    try:
                        p = json.loads(r["payload"])
                        seen = epoch(r["last_at"])
                        if (
                            p["job_id"] != pair[0]
                            or p["market_key"] != pair[1]
                            or p["backend"] != original["backend"]
                            or p["accepted"] is not True
                            or p["same_input"] is not True
                            or p["target_pct"] != original["target_pct"]
                            or p["side"] != r["side"]
                            or p["outcome"] != r["outcome"]
                            or abs(epoch(p["known_at"]) - original["known_at"]) > 0.001
                            or abs(epoch(p["expires_at"]) - original["expires_at"])
                            > 0.001
                            or not original["known_at"] <= seen < original["expires_at"]
                        ):
                            continue
                        row = dict(
                            original,
                            at=seen,
                            side=r["side"],
                            same_input=True,
                            outcome=r["outcome"],
                            quantity_before_qpu=p.get("quantity_before_qpu"),
                            quantity_after_qpu=p.get("quantity_after_qpu"),
                        )
                        if p.get("order_id") and row["outcome"] == "ejecutada":
                            row["order_id"] = self._confirmed_order(
                                p["order_id"], original
                            )
                            if not row["order_id"]:
                                row["outcome"] = "dictamen_observado"
                        current = results[pair]
                        if (effect_rank(row), seen) > (
                            effect_rank(current),
                            current["at"],
                        ):
                            results[pair] = row
                    except ValueError, TypeError, KeyError, OverflowError:
                        continue
        except sqlite3.Error, OSError:
            for old in self.rows:
                pair = (old["job_id"], old["market_key"])
                if pair in results and old["same_input"]:
                    results[pair] = old
        return results

    def get(self):
        now = self.clock()
        with self.lock:
            if time.monotonic() >= self.next_read:
                try:
                    with closing(
                        readonly(self.directory / "qpu-evidence.sqlite3")
                    ) as db:
                        self._measurements(db)
                    results = self._effects()
                    self.rows = sorted(
                        results.values(),
                        key=lambda r: (r["known_at"], effect_rank(r), r["at"]),
                        reverse=True,
                    )
                except sqlite3.Error, OSError:
                    pass
                self.next_read = time.monotonic() + self.interval
            recent = []
            historical = []
            seen = set()
            for record in self.rows:
                key = record["market_key"]
                if record["known_at"] > now:
                    continue
                if record["at"] > now:
                    record = self.observed[(record["job_id"], key)]
                visible = dict(
                    record,
                    in_window=bool(record["known_at"] <= now < record["expires_at"]),
                )
                if key in seen:
                    if len(historical) < 16:
                        historical.append(visible)
                elif len(recent) < 48:
                    seen.add(key)
                    recent.append(visible)
            recent.sort(
                key=lambda r: (r["known_at"], effect_rank(r), r["at"]), reverse=True
            )
            recent.extend(historical)
        return dict(
            checked_at=stamp(now), latest=recent[0] if recent else None, recent=recent
        )
