"""Event-sourced, long-only paper account. A SQLite write transaction is the sole writer."""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from brokers.simulator.venue import BROKER, SYMBOL, Quote, execution
from risk.director import Limits, veto
from strategies.momentum import signal


class IntegrityError(ValueError):
    """Local paper evidence or account state failed verification."""


def _json(data):
    return json.dumps(
        data, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _digest(data):
    return hashlib.sha256(_json(data).encode("ascii")).hexdigest()


def _utc():
    return datetime.now(timezone.utc)


class Ledger:
    def __init__(self, path, *, profile="research", clock=_utc):
        if profile not in ("research", "micro", None):
            raise ValueError("unknown account profile")
        self.path = Path(path)
        self.clock = clock
        self.limits = Limits()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection(write=True) as db:
            initialized = db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='paper_events'"
            ).fetchone()
            db.execute(
                "CREATE TABLE IF NOT EXISTS paper_events (id INTEGER PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS venue_receipts (request_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            if not initialized:
                if profile is None:
                    raise ValueError("existing account required")
                eur = 10000 if profile == "research" else 100
                self._append(
                    db,
                    "opened",
                    {
                        "profile": profile,
                        "eur": eur,
                        "fx_chf_per_eur": 0.95,
                        "cash_cents": eur * 95,
                        "schema": 1,
                    },
                )
            state = self._read(db)
            if profile is not None and state["profile"] != profile:
                raise ValueError("account profile mismatch")

    @contextmanager
    def _connection(self, write=False):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _append(self, db, kind, body):
        previous = db.execute(
            "SELECT id,digest FROM paper_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        seq, prev_hash = (previous[0] + 1, previous[1]) if previous else (1, "")
        payload = {
            "seq": seq,
            "previous": prev_hash,
            "kind": kind,
            "at": self.clock().isoformat(),
            "data": body,
        }
        db.execute(
            "INSERT INTO paper_events VALUES(?,?,?)",
            (seq, _json(payload), _digest(payload)),
        )

    def _read(self, db):
        s = dict(
            cash=0,
            held=0,
            basis=0,
            realized=0,
            fees=0,
            mid=0,
            peak=0,
            day_open=0,
            day="",
            count=0,
            chain="",
            profile="",
            initial=0,
            orders={},
            halted=False,
            primary_down=False,
            online=True,
            demo_steps=0,
        )
        for seq, payload, digest in db.execute(
            "SELECT id,payload,digest FROM paper_events ORDER BY id"
        ):
            event = json.loads(payload)
            if (
                seq != s["count"] + 1
                or event["seq"] != seq
                or event["previous"] != s["chain"]
                or _digest(event) != digest
            ):
                raise IntegrityError("audit_chain_mismatch")
            s["count"], s["chain"] = seq, digest
            kind, data = event["kind"], event["data"]
            if kind == "opened":
                s.update(
                    cash=data["cash_cents"],
                    initial=data["cash_cents"],
                    peak=data["cash_cents"],
                    profile=data["profile"],
                )
            if event["at"][:10] != s["day"]:
                s.update(
                    day=event["at"][:10], day_open=s["cash"] + s["held"] * s["mid"]
                )
            if kind == "control":
                self._apply_control(s, data["action"])
            elif kind == "reconciliation_failed":
                s["primary_down"] = True
            if kind in ("decision", "settled", "request_cancelled"):
                if kind == "decision" and data["strategy"] == "momentum-demo-v1":
                    s["demo_steps"] += 1
                s["orders"][data["request_id"]] = data
                if data["mark_valid"]:
                    s["mid"] = data["mid_cents"]
                if data["status"] in ("filled", "partially_filled"):
                    f = data["fill"]
                    value, fee = f["price_cents"] * f["quantity"], f["commission_cents"]
                    s["fees"] += fee
                    if data["side"] == "buy":
                        s["cash"] -= value + fee
                        s["basis"] += value + fee
                        s["held"] += f["quantity"]
                    else:
                        basis = s["basis"] * f["quantity"] // s["held"]
                        s["realized"] += value - fee - basis
                        s["cash"] += value - fee
                        s["basis"] -= basis
                        s["held"] -= f["quantity"]
            s["peak"] = max(s["peak"], s["cash"] + s["held"] * s["mid"])
        if not s["profile"]:
            raise IntegrityError("missing_account_genesis")
        return s

    @staticmethod
    def _apply_control(s, action):
        if action in ("halt", "resume"):
            s["halted"] = action == "halt"
        elif action in ("broker_down", "broker_up"):
            s["online"] = action == "broker_up"
            if not s["online"]:
                s["primary_down"] = True
        elif action in ("primary_down", "reconcile"):
            s["primary_down"] = action == "primary_down"

    @staticmethod
    def _unknown(s):
        return [r for r in s["orders"].values() if r["status"] == "unknown"]

    def _public(self, s):
        units, mark = s["held"], s["mid"]
        equity = s["cash"] + units * mark
        positions = (
            [
                {
                    "symbol": SYMBOL,
                    "broker": BROKER,
                    "quantity": units,
                    "market_value_chf": units * mark / 100,
                    "mark_chf": mark / 100,
                    "cost_basis_chf": s["basis"] / 100,
                }
            ]
            if units
            else []
        )
        return {
            "mode": "paper",
            "source": "simulated",
            "currency": "CHF",
            "profile": s["profile"],
            "initial_chf": s["initial"] / 100,
            "cash_chf": s["cash"] / 100,
            "equity_chf": equity / 100,
            "net_pnl_chf": (equity - s["initial"]) / 100,
            "realized_pnl_chf": s["realized"] / 100,
            "commission_chf": s["fees"] / 100,
            "positions": positions,
            "halted": s["halted"],
            "reconciliation_required": s["primary_down"] or bool(self._unknown(s)),
            "broker_online": s["online"],
            "audit_events": s["count"],
            "audit_hash": s["chain"],
            "order_count": len(s["orders"]),
            "orders": list(reversed(s["orders"].values()))[:100],
        }

    def state(self):
        with self._connection() as db:
            return self._public(self._read(db))

    def orders(self):
        """One latest receipt per decision, in original submission order, from a single snapshot."""
        with self._connection() as db:
            return list(self._read(db)["orders"].values())

    def audit(self, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("invalid audit limit")
        with self._connection() as db:
            self._read(db)
            return [
                dict(json.loads(row[0]), digest=row[1])
                for row in db.execute(
                    "SELECT payload,digest FROM paper_events ORDER BY id DESC LIMIT ?",
                    (limit,),
                )
            ]

    @staticmethod
    def _key(request_id):
        if not isinstance(request_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9._:-]{1,96}", request_id
        ):
            raise ValueError("invalid request_id")

    @staticmethod
    def _previous(state, key, fingerprint):
        previous = state["orders"].get(key)
        if previous and previous["fingerprint"] != fingerprint:
            raise ValueError("request_id_conflict")
        return previous

    def reconcile_demo(self, request_id):
        """Resolve a client timeout without retrying its execution on the client's behalf."""
        self._key(request_id)
        fingerprint = _digest("momentum-demo-v1")
        with self._connection(write=True) as db:
            state = self._read(db)
            existing = self._previous(state, request_id, fingerprint)
            if existing:
                return existing
            receipt = {
                "request_id": request_id,
                "fingerprint": fingerprint,
                "strategy": "momentum-demo-v1",
                "source": "simulated",
                "symbol": SYMBOL,
                "broker": BROKER,
                "side": "abstain",
                "at": self.clock().isoformat(),
                "quantity": 0,
                "quote": None,
                "mid_cents": None,
                "mark_valid": False,
                "input_window_cents": [],
                "status": "cancelled",
                "reason": "cancelled_before_submission",
                "fill": None,
                "evidence": {
                    "authority": "client_reconciliation",
                    "previous_audit_hash": state["chain"],
                },
            }
            self._append(db, "request_cancelled", receipt)
            return receipt

    def demo(self, request_id):
        self._key(request_id)
        fingerprint = _digest("momentum-demo-v1")
        with self._connection(write=True) as db:
            s = self._read(db)
            previous = self._previous(s, request_id, fingerprint)
            if previous:
                return previous
            # A reproducible round trip followed by a window with no directional signal.
            windows = ([980, 990, 1000], [1010, 1000, 990], [990, 990, 990])
            prices = windows[s["demo_steps"] % len(windows)]
            quote = Quote(prices[-1] - 1, prices[-1] + 1, self.clock())
            return self._decide(
                db,
                s,
                request_id,
                fingerprint,
                signal(prices),
                1,
                quote,
                "momentum-demo-v1",
                prices,
                False,
            )

    def submit(
        self,
        request_id,
        side,
        quantity,
        quote,
        *,
        mode="paper",
        simulate_lost_ack=False,
    ):
        self._key(request_id)
        if mode != "paper":
            raise ValueError("live_execution_disabled")
        if (
            side not in ("buy", "sell")
            or type(quantity) is not int
            or not 0 < quantity <= 10**6
        ):
            raise ValueError("invalid order")
        if not isinstance(quote, Quote) or type(simulate_lost_ack) is not bool:
            raise ValueError("invalid simulated execution input")
        fp = _digest([side, quantity, quote.record(), mode, simulate_lost_ack])
        with self._connection(write=True) as db:
            s = self._read(db)
            previous = self._previous(s, request_id, fp)
            if previous:
                return previous
            return self._decide(
                db,
                s,
                request_id,
                fp,
                side,
                quantity,
                quote,
                "manual-paper-v1",
                [],
                simulate_lost_ack,
            )

    def _decide(self, db, s, key, fp, side, qty, quote, strategy, prices, lost_ack):
        now = self.clock()
        fill = execution(side, qty, quote) if side != "hold" else None
        day_open = (
            s["day_open"]
            if s["day"] == now.isoformat()[:10]
            else s["cash"] + s["held"] * s["mid"]
        )
        reason = veto(
            limits=self.limits,
            quote=quote,
            now=now,
            side=side,
            quantity=qty,
            fill=fill,
            cash=s["cash"],
            held=s["held"],
            peak=s["peak"],
            day_open=day_open,
            halted=s["halted"],
            reconciled=not s["primary_down"] and not self._unknown(s),
            online=s["online"],
        )
        receipt = {
            "request_id": key,
            "fingerprint": fp,
            "strategy": strategy,
            "source": "simulated",
            "symbol": SYMBOL,
            "broker": BROKER,
            "side": side,
            "quantity": qty,
            "at": now.isoformat(),
            "quote": quote.record(),
            "input_window_cents": prices,
            "mid_cents": quote.mid,
            "mark_valid": s["online"]
            and 0
            <= (now - quote.at).total_seconds()
            <= self.limits.max_data_age_seconds,
            "status": "rejected" if reason else "approved",
            "reason": reason,
            "fill": None,
        }
        receipt["evidence"] = {
            "mode": "paper",
            "venue": "synthetic-local",
            "currency": "CHF",
            "expected_touch_cents": quote.ask_cents
            if side == "buy"
            else quote.bid_cents,
            "authority": "manual paper instruction"
            if not prices
            else "explicit demonstration request",
            "risk_actor": "deterministic-director-v1",
            "risk_verdict": reason or "permitted",
            "risk_limits": asdict(self.limits),
            "cash_before_cents": s["cash"],
            "held_before": s["held"],
            "basis_before_cents": s["basis"],
            "mark_before_cents": s["mid"],
            "previous_audit_hash": s["chain"],
            "predictive_model": None,
            "confidence": None,
            "debate": None,
        }
        if side == "hold" and reason == "no_liquidity":
            receipt.update(
                status="abstained", reason="no_directional_signal", quantity=0
            )
            receipt["evidence"].update(
                risk_verdict="no_order_requested", expected_touch_cents=None
            )
        if not reason and side != "hold":
            db.execute("INSERT INTO venue_receipts VALUES(?,?)", (key, _json(fill)))
            receipt["venue_hash"] = _digest(fill)
            if lost_ack:
                receipt.update(status="unknown", reason="acknowledgment_lost")
            else:
                self._attach_fill(receipt, fill)
        self._append(db, "decision", receipt)
        return receipt

    @staticmethod
    def _attach_fill(receipt, fill):
        partial = fill["quantity"] < receipt["quantity"]
        receipt.update(
            fill=fill,
            status="partially_filled" if partial else "filled",
            reason="ioc_remainder_cancelled" if partial else None,
            filled_quantity=fill["quantity"],
            price_chf=fill["price_cents"] / 100,
            commission_chf=fill["commission_cents"] / 100,
        )
        if receipt["side"] == "sell" and "evidence" in receipt:
            evidence = receipt["evidence"]
            used_basis = (
                evidence["basis_before_cents"]
                * fill["quantity"]
                // evidence["held_before"]
            )
            receipt["realized_net_cents"] = (
                fill["quantity"] * fill["price_cents"]
                - fill["commission_cents"]
                - used_basis
            )

    def control(self, action):
        if action not in (
            "halt",
            "resume",
            "broker_up",
            "broker_down",
            "reconcile",
            "primary_down",
            "cancel_pending",
        ):
            raise ValueError("unsupported_control")
        with self._connection(write=True) as db:
            s = self._read(db)
            if action == "resume" and (
                s["primary_down"] or self._unknown(s) or not s["online"]
            ):
                raise ValueError("reconcile_before_resume")
            if action == "reconcile":
                if not s["online"]:
                    raise ValueError("broker_offline")
                # Check the whole venue statement before booking any previously unknown fill.
                fills = {}
                issue = None
                for order in s["orders"].values():
                    if "venue_hash" not in order:
                        continue
                    row = db.execute(
                        "SELECT payload FROM venue_receipts WHERE request_id=?",
                        (order["request_id"],),
                    ).fetchone()
                    try:
                        fill = json.loads(row[0]) if row else None
                    except ValueError, TypeError:
                        fill = None
                    if not fill or _digest(fill) != order["venue_hash"]:
                        issue = "venue_receipt_mismatch"
                        break
                    if order["status"] == "unknown":
                        fills[order["request_id"]] = fill
                expected = sum("venue_hash" in order for order in s["orders"].values())
                if (
                    not issue
                    and db.execute("SELECT COUNT(*) FROM venue_receipts").fetchone()[0]
                    != expected
                ):
                    issue = "orphaned_venue_receipt"
                if issue:
                    self._append(db, "reconciliation_failed", {"reason": issue})
                    db.commit()  # The veto must survive the error returned to the caller.
                    raise IntegrityError(issue)
                for key, fill in fills.items():
                    receipt = dict(s["orders"][key])
                    self._attach_fill(receipt, fill)
                    receipt["mark_valid"] = False
                    self._append(db, "settled", receipt)
            # IOC leaves no resting orders; unknown acknowledgments must reconcile first.
            if action == "cancel_pending" and self._unknown(s):
                raise ValueError("reconcile_before_cancel")
            if action == "halt" and s["halted"]:
                return self._public(s)
            self._append(db, "control", {"action": action})
            return self._public(self._read(db))
