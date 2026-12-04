"""Deterministic event-driven PAPER execution. No live broker order path exists.

Market orders execute on the first *later* quote, never on a bar used to decide.
Only quoted top-of-book liquidity is consumed. No HFT profits are inferred from OHLCV.
Cash accounting is spot style; derivatives valuation lives in valuation.py separately.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
import json
import math
from pathlib import Path
import time
import uuid

import numpy as np

from .contracts import AssetClass, CostModel, Instrument, Order, PaperRiskLimits, Quote, timestamp, utc
from .persistence import Ledger, canonical


class PaperBroker:
    def __init__(self, path: str | Path, account_id: str = "paper_100", starting_cash: float = 100.0,
                 currency: str = "EUR", limits: PaperRiskLimits | None = None,
                 costs: CostModel | None = None, holder: str | None = None):
        if not math.isfinite(starting_cash) or starting_cash <= 0 or not account_id or not isinstance(currency, str) or len(currency) != 3:
            raise ValueError("Positive paper cash and account id required")
        self.ledger = Ledger(path)
        self.account_id = account_id
        self.limits = limits or PaperRiskLimits()
        self.costs = costs or CostModel()
        self.holder = holder or str(uuid.uuid4())
        with self.ledger.transaction() as con:
            old = con.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            if old and (old["currency"] != currency or not math.isclose(old["initial_cash"], starting_cash)):
                raise ValueError("Existing account has different currency or initial paper capital")
            if not old:
                con.execute("INSERT INTO accounts VALUES(?,?,?,?,?,?,?,?,?)", (account_id, currency, starting_cash, starting_cash, starting_cash, None, starting_cash, 0, ""))
                self.ledger.append_in(con, "paper_account_created", {"account": account_id, "cash": starting_cash, "currency": currency, "real_money": False})
        self.token = self.ledger.acquire_lease(account_id, self.holder)
        configuration = canonical({"limits": asdict(self.limits), "costs": asdict(self.costs)})
        try:
            with self.ledger.transaction() as con:
                self._authorize(con)
                runtime = con.execute("SELECT * FROM account_runtime WHERE account=?", (account_id,)).fetchone()
                if runtime and runtime["configuration"] != configuration:
                    raise ValueError("An existing paper account has immutable costs/risk limits; use a new account for a new configuration")
                if not runtime:
                    # Preserve chronology when opening a ledger created by an
                    # earlier version which did not persist a global account clock.
                    clocks = []
                    for q in con.execute("SELECT payload FROM quotes WHERE account=?", (account_id,)):
                        payload = json.loads(q[0])
                        clocks.append(timestamp(payload.get("available_at") or payload["at"]))
                    for o in con.execute("SELECT payload FROM orders WHERE account=?", (account_id,)):
                        clocks.append(timestamp(json.loads(o[0])["created_at"]))
                    con.execute("INSERT INTO account_runtime VALUES(?,?,?)", (account_id, max(clocks) if clocks else None, configuration))
        except BaseException:
            self.ledger.release_lease(account_id, self.holder, self.token)
            raise

    def _authorize(self, con):
        self.ledger.require_lease(con, self.account_id, self.holder, self.token)
        con.execute("UPDATE leases SET expires=? WHERE account=? AND holder=? AND token=?", (time.time() + 60, self.account_id, self.holder, self.token))

    def _advance_clock(self, con, at: str):
        """Monotonic observed/decision time shared by all symbols of this account."""
        at = timestamp(at)
        row = con.execute("SELECT observed_at FROM account_runtime WHERE account=?", (self.account_id,)).fetchone()
        if row and row[0] and at < row[0]:
            raise ValueError("Account observation/decision clock cannot move backwards")
        con.execute("UPDATE account_runtime SET observed_at=? WHERE account=?", (at, self.account_id))

    def _roll_day(self, con, at: str, previous_equity: float):
        day = utc(at).date().isoformat()
        old = con.execute("SELECT day FROM accounts WHERE id=?", (self.account_id,)).fetchone()
        if old["day"] != day:
            con.execute("UPDATE accounts SET day=?,day_equity=? WHERE id=?", (day, previous_equity, self.account_id))

    def close(self):
        self.ledger.release_lease(self.account_id, self.holder, self.token)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def register_instrument(self, instrument: Instrument):
        with self.ledger.transaction() as con:
            self._authorize(con)
            existing = con.execute("SELECT payload FROM instruments WHERE symbol=?", (instrument.symbol,)).fetchone()
            payload = canonical(instrument.to_dict())
            if existing and existing[0] != payload:
                raise ValueError("Instrument definition is immutable; use a different instrument id")
            con.execute("INSERT OR IGNORE INTO instruments VALUES(?,?)", (instrument.symbol, payload))

    @staticmethod
    def _instrument(con, symbol) -> Instrument:
        row = con.execute("SELECT payload FROM instruments WHERE symbol=?", (symbol,)).fetchone()
        if not row:
            raise ValueError(f"Unknown instrument: {symbol}")
        return Instrument(**json.loads(row[0]))

    def _snapshot(self, con) -> dict:
        account = dict(con.execute("SELECT * FROM accounts WHERE id=?", (self.account_id,)).fetchone())
        positions = []
        market_value, gross = 0.0, 0.0
        for row in con.execute("SELECT * FROM positions WHERE account=?", (self.account_id,)):
            pos = dict(row)
            if abs(pos["quantity"]) < 1e-12:
                continue
            quote = con.execute("SELECT payload FROM quotes WHERE account=? AND symbol=?", (self.account_id, pos["symbol"])).fetchone()
            if not quote:
                raise RuntimeError("Position missing valuation quote")
            mid = Quote(**json.loads(quote[0])).mid
            instrument = self._instrument(con, pos["symbol"])
            value = pos["quantity"] * mid * instrument.multiplier
            pos.update({"mark": mid, "market_value": value, "unrealized_pnl": (mid - pos["average_price"]) * pos["quantity"] * instrument.multiplier})
            positions.append(pos)
            market_value += value
            gross += abs(value)
        equity = account["cash"] + market_value
        clock = con.execute("SELECT observed_at FROM account_runtime WHERE account=?", (self.account_id,)).fetchone()
        return {**account, "mode": "PAPER", "positions": positions, "equity": equity, "gross_exposure": gross, "leverage": gross / equity if equity > 0 else None,
                "observed_at": clock[0] if clock else None}

    def snapshot(self) -> dict:
        with self.ledger.transaction() as con:
            return self._snapshot(con)

    def _risk_reason(self, con, order: Order, quote: Quote, quantity: float, price: float, fee: float) -> str | None:
        instrument = self._instrument(con, order.symbol)
        snapshot = self._snapshot(con)
        if instrument.currency != snapshot["currency"]:
            return "FX conversion required before this spot account can trade the instrument"
        if instrument.asset_class in (AssetClass.FUTURE, AssetClass.OPTION, AssetClass.CFD, AssetClass.INDEX):
            return "Instrument has valuation/metadata support; spot matching does not implement its settlement"
        if instrument.expiry and utc(snapshot["observed_at"] or quote.available_at or quote.at) >= utc(instrument.expiry):
            return "Instrument expired"
        position = next((p for p in snapshot["positions"] if p["symbol"] == order.symbol), None)
        old_q = position["quantity"] if position else 0.0
        signed = quantity if order.side == "buy" else -quantity
        new_q = old_q + signed
        reducing = abs(new_q) <= abs(old_q) + 1e-10 and old_q * new_q >= -1e-10
        if snapshot["stopped"] and not reducing:
            return "Account kill switch blocks increasing risk"
        if new_q < -1e-10 and not self.limits.allow_short:
            return "Short selling disabled"
        notional = abs(quantity * price * instrument.multiplier)
        previous_notional = con.execute("SELECT COALESCE(SUM(quantity*price),0) FROM fills WHERE account=? AND order_id=?", (self.account_id, order.client_order_id)).fetchone()[0] * instrument.multiplier
        if self.limits.max_order_notional is not None and notional + previous_notional > self.limits.max_order_notional + 1e-8:
            return "Order notional limit"
        cash = snapshot["cash"] - signed * price * instrument.multiplier - fee
        equity = snapshot["equity"] + signed * (quote.mid - price) * instrument.multiplier - fee
        if equity <= 0:
            return "Nonpositive equity"
        if cash < -1e-8 and self.limits.max_leverage <= 1:
            return "Insufficient cash including costs"
        if not reducing:
            for p in snapshot["positions"]:
                mark = con.execute("SELECT payload FROM quotes WHERE account=? AND symbol=?", (self.account_id, p["symbol"])).fetchone()
                age = (utc(snapshot["observed_at"] or order.created_at) - utc(json.loads(mark[0])["at"])).total_seconds()
                if age > self.limits.max_quote_age_seconds:
                    return "Stale portfolio valuation blocks increasing risk"
            if self.limits.max_spread_bps is not None and (quote.ask - quote.bid) / quote.mid * 10000 > self.limits.max_spread_bps:
                return "Spread limit"
            gross = snapshot["gross_exposure"] - abs(old_q * quote.mid * instrument.multiplier) + abs(new_q * quote.mid * instrument.multiplier)
            if gross / equity > min(self.limits.max_gross_exposure, self.limits.max_leverage) + 1e-8:
                return "Gross exposure or leverage limit"
            projected_values = [abs(p["market_value"]) for p in snapshot["positions"] if p["symbol"] != order.symbol]
            projected_values.append(abs(new_q * quote.mid * instrument.multiplier))
            if self.limits.max_symbol_weight is not None and max(projected_values, default=0) / equity > self.limits.max_symbol_weight + 1e-8:
                return "Symbol concentration limit"
        return None

    def submit(self, order: Order, quote: Quote) -> dict:
        if quote.symbol != order.symbol:
            raise ValueError("Order and quote symbols differ")
        age = (utc(order.created_at) - utc(quote.at)).total_seconds()
        if age < 0 or age > self.limits.max_quote_age_seconds or utc(quote.available_at or quote.at) > utc(order.created_at):
            raise ValueError("Quote is unavailable, from the future, or stale at decision time")
        with self.ledger.transaction() as con:
            self._authorize(con)
            existing = con.execute("SELECT * FROM orders WHERE account=? AND id=?", (self.account_id, order.client_order_id)).fetchone()
            body = canonical(order.to_dict())
            if existing:
                if existing["payload"] != body:
                    raise ValueError("Idempotency key already belongs to a different order")
                return dict(existing)
            inst = self._instrument(con, order.symbol)
            if order.quantity + 1e-12 < inst.min_quantity or not math.isclose(order.quantity / inst.quantity_step, round(order.quantity / inst.quantity_step), rel_tol=0, abs_tol=1e-5):
                raise ValueError("Quantity violates instrument minimum or step")
            for value in (order.limit_price, order.stop_price):
                if value is not None and not math.isclose(value / inst.tick_size, round(value / inst.tick_size), rel_tol=0, abs_tol=1e-7):
                    raise ValueError("Order price violates tick size")
            last_quote = con.execute("SELECT payload FROM quotes WHERE account=? AND symbol=?", (self.account_id, quote.symbol)).fetchone()
            if last_quote and utc(json.loads(last_quote[0])["at"]) > utc(quote.at):
                raise ValueError("Decision quote predates the account's latest mark")
            if last_quote and utc(json.loads(last_quote[0])["at"]) == utc(quote.at) and last_quote[0] != canonical(quote.to_dict()):
                raise ValueError("Conflicting quote at identical event timestamp")
            previous_equity = self._snapshot(con)["equity"]
            self._advance_clock(con, order.created_at)
            self._roll_day(con, order.created_at, previous_equity)
            con.execute("INSERT INTO quotes VALUES(?,?,?) ON CONFLICT(account,symbol) DO UPDATE SET payload=excluded.payload", (self.account_id, quote.symbol, canonical(quote.to_dict())))
            self._mark_risk(con, order.created_at)
            reference = quote.ask if order.side == "buy" else quote.bid
            reference *= 1 + (1 if order.side == "buy" else -1) * self.costs.slippage_bps / 10000
            fee = max(self.costs.minimum_commission, order.quantity * reference * inst.multiplier * self.costs.commission_bps / 10000)
            reason = self._risk_reason(con, order, quote, order.quantity, reference, fee)
            status = "rejected" if reason else "accepted"
            trail = quote.bid if order.side == "sell" else quote.ask
            con.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?)", (self.account_id, order.client_order_id, body, status, 0.0, 0, trail, reason or ""))
            self.ledger.append_in(con, "order_submitted", {"account": self.account_id, "order": order.to_dict(), "status": status, "reason": reason}, timestamp(order.created_at))
            return dict(con.execute("SELECT * FROM orders WHERE account=? AND id=?", (self.account_id, order.client_order_id)).fetchone())

    def cancel(self, order_id: str) -> str:
        with self.ledger.transaction() as con:
            self._authorize(con)
            row = con.execute("SELECT status FROM orders WHERE account=? AND id=?", (self.account_id, order_id)).fetchone()
            if not row:
                raise ValueError("Unknown order")
            if row[0] in ("accepted", "partial"):
                con.execute("UPDATE orders SET status='cancelled' WHERE account=? AND id=?", (self.account_id, order_id))
                self.ledger.append_in(con, "order_cancelled", {"account": self.account_id, "id": order_id})
                return "cancelled"
            return row[0]

    def stop(self, reason: str = "owner_request", cancel_open_orders: bool = True):
        """Stop entries; optionally cancel pending orders. Does not liquidate positions."""
        with self.ledger.transaction() as con:
            self._authorize(con)
            con.execute("UPDATE accounts SET stopped=1,reason=? WHERE id=?", (reason, self.account_id))
            if cancel_open_orders:
                con.execute("UPDATE orders SET status='cancelled',reason=? WHERE account=? AND status IN ('accepted','partial')", (reason, self.account_id))
            self.ledger.append_in(con, "kill_switch", {"account": self.account_id, "reason": reason, "cancelled_pending": cancel_open_orders, "positions_liquidated": False})

    def resume(self, reason: str):
        if not reason.strip():
            raise ValueError("Explicit restart reason required")
        with self.ledger.transaction() as con:
            self._authorize(con)
            con.execute("UPDATE accounts SET stopped=0,reason='' WHERE id=?", (self.account_id,))
            self.ledger.append_in(con, "paper_resumed", {"account": self.account_id, "reason": reason})

    def _mark_risk(self, con, observed_at: str):
        state = self._snapshot(con)
        daily_start = state["day_equity"]
        peak = max(state["peak"], state["equity"])
        con.execute("UPDATE accounts SET peak=? WHERE id=?", (peak, self.account_id))
        drawdown = 1 - state["equity"] / peak if peak > 0 else 1
        loss = 1 - state["equity"] / daily_start if daily_start > 0 else 1
        equity = state["equity"]
        gross_limit = min(self.limits.max_gross_exposure, self.limits.max_leverage)
        concentration = max((abs(p["market_value"]) for p in state["positions"]), default=0)
        reason = ("nonpositive_equity" if equity <= 0 else
                  "drawdown_limit" if self.limits.max_drawdown is not None and drawdown + 1e-12 >= self.limits.max_drawdown else
                  "daily_loss_limit" if self.limits.max_daily_loss is not None and loss + 1e-12 >= self.limits.max_daily_loss else
                  "gross_exposure_limit" if state["gross_exposure"] / equity > gross_limit + 1e-8 else
                  "concentration_limit" if self.limits.max_symbol_weight is not None and concentration / equity > self.limits.max_symbol_weight + 1e-8 else "")
        if reason and not state["stopped"]:
            con.execute("UPDATE accounts SET stopped=1,reason=? WHERE id=?", (reason, self.account_id))
            self.ledger.append_in(con, "risk_veto", {"account": self.account_id, "reason": reason, "equity": state["equity"]}, timestamp(observed_at))

    def on_quote(self, quote: Quote) -> list[dict]:
        """Consume at available_at, in account-wide arrival order, sharing depth FIFO.

        A delayed observation never fills a decision made after its market event.
        Fill timestamps represent availability/processing, not backdated event time.
        """
        fills = []
        with self.ledger.transaction() as con:
            self._authorize(con)
            inst = self._instrument(con, quote.symbol)
            old_quote = con.execute("SELECT payload FROM quotes WHERE account=? AND symbol=?", (self.account_id, quote.symbol)).fetchone()
            payload = canonical(quote.to_dict())
            if old_quote:
                old = json.loads(old_quote[0])
                if utc(quote.at) < utc(old["at"]):
                    raise ValueError("Out-of-order quote rejected")
                if utc(quote.at) == utc(old["at"]):
                    if payload == old_quote[0]:
                        return []
                    raise ValueError("Conflicting quote at identical event timestamp")
            observed_at = quote.available_at or quote.at
            if (utc(observed_at) - utc(quote.at)).total_seconds() > self.limits.max_quote_age_seconds:
                raise ValueError("Quote was already stale when it became available")
            previous_equity = self._snapshot(con)["equity"]
            self._advance_clock(con, observed_at)
            self._roll_day(con, observed_at, previous_equity)
            con.execute("INSERT INTO quotes VALUES(?,?,?) ON CONFLICT(account,symbol) DO UPDATE SET payload=excluded.payload", (self.account_id, quote.symbol, payload))
            self._mark_risk(con, observed_at)
            remaining_liquidity = {"buy": quote.ask_size * self.limits.max_participation, "sell": quote.bid_size * self.limits.max_participation}
            rows = con.execute("SELECT * FROM orders WHERE account=? AND status IN ('accepted','partial') ORDER BY rowid", (self.account_id,)).fetchall()
            for row in rows:
                order = Order(**json.loads(row["payload"]))
                if order.expires_at and utc(observed_at) >= utc(order.expires_at):
                    con.execute("UPDATE orders SET status='expired' WHERE account=? AND id=?", (self.account_id, row["id"]))
                    self.ledger.append_in(con, "order_expired", {"account": self.account_id, "id": row["id"]}, timestamp(observed_at))
                    continue
                if order.symbol != quote.symbol or utc(quote.at) <= utc(order.created_at):
                    continue
                side_price = quote.ask if order.side == "buy" else quote.bid
                triggered = bool(row["triggered"])
                if order.kind == "trailing_stop":
                    trail = max(row["trail"], quote.bid) if order.side == "sell" else min(row["trail"], quote.ask)
                    con.execute("UPDATE orders SET trail=? WHERE account=? AND id=?", (trail, self.account_id, row["id"]))
                    triggered |= quote.bid <= trail - order.trailing_distance if order.side == "sell" else quote.ask >= trail + order.trailing_distance
                elif order.kind in ("stop", "stop_limit"):
                    triggered |= side_price >= order.stop_price if order.side == "buy" else side_price <= order.stop_price
                else:
                    triggered = True
                if not triggered:
                    continue
                con.execute("UPDATE orders SET triggered=1 WHERE account=? AND id=?", (self.account_id, row["id"]))
                price = side_price * (1 + (1 if order.side == "buy" else -1) * self.costs.slippage_bps / 10000)
                if order.kind in ("limit", "stop_limit"):
                    if (order.side == "buy" and price > order.limit_price) or (order.side == "sell" and price < order.limit_price):
                        continue
                quantity = min(order.quantity - row["filled"], remaining_liquidity[order.side])
                quantity = math.floor((quantity + 1e-12) / inst.quantity_step) * inst.quantity_step
                if quantity + 1e-12 < inst.min_quantity:
                    continue
                fee = max(self.costs.minimum_commission, quantity * price * inst.multiplier * self.costs.commission_bps / 10000)
                reason = self._risk_reason(con, order, quote, quantity, price, fee)
                if reason:
                    con.execute("UPDATE orders SET status='rejected',reason=? WHERE account=? AND id=?", (reason, self.account_id, row["id"]))
                    self.ledger.append_in(con, "order_risk_rejected", {"account": self.account_id, "id": row["id"], "reason": reason}, timestamp(observed_at))
                    continue
                pos = con.execute("SELECT * FROM positions WHERE account=? AND symbol=?", (self.account_id, order.symbol)).fetchone()
                old_q, old_avg, old_realized = (pos["quantity"], pos["average_price"], pos["realized_pnl"]) if pos else (0.0, 0.0, 0.0)
                signed = quantity if order.side == "buy" else -quantity
                new_q = old_q + signed
                realized = -fee
                if old_q * signed < 0:
                    realized += min(abs(old_q), quantity) * (price - old_avg) * (1 if old_q > 0 else -1) * inst.multiplier
                if abs(new_q) < 1e-10:
                    new_q, average = 0.0, 0.0
                elif old_q * signed >= 0:
                    average = (abs(old_q) * old_avg + quantity * price) / abs(new_q)
                elif old_q * new_q > 0:
                    average = old_avg
                else:
                    average = price
                con.execute("INSERT INTO positions VALUES(?,?,?,?,?) ON CONFLICT(account,symbol) DO UPDATE SET quantity=excluded.quantity,average_price=excluded.average_price,realized_pnl=excluded.realized_pnl", (self.account_id, order.symbol, new_q, average, old_realized + realized))
                con.execute("UPDATE accounts SET cash=cash-? WHERE id=?", (signed * price * inst.multiplier + fee, self.account_id))
                filled = row["filled"] + quantity
                status = "filled" if filled >= order.quantity - 1e-10 else "partial"
                con.execute("UPDATE orders SET filled=?,status=? WHERE account=? AND id=?", (filled, status, self.account_id, row["id"]))
                con.execute("INSERT INTO fills(account,order_id,symbol,at,side,quantity,price,commission,realized_pnl) VALUES(?,?,?,?,?,?,?,?,?)", (self.account_id, row["id"], order.symbol, timestamp(observed_at), order.side, quantity, price, fee, realized))
                fill = dict(con.execute("SELECT * FROM fills WHERE id=last_insert_rowid()").fetchone())
                self.ledger.append_in(con, "paper_fill", {**fill, "quote_event_at": quote.at}, timestamp(observed_at))
                fills.append(fill)
                remaining_liquidity[order.side] -= quantity
                self._mark_risk(con, observed_at)
            self._mark_risk(con, observed_at)
        return fills

    def accrue_financing(self, elapsed_days: float, at: str) -> float:
        """Accrue once for an explicit, nonoverlapping ACT/365 period ending at at.

        Uses balances at invocation throughout the supplied interval. Call at each
        change of funded/borrowed exposure; historical weighted balances are not
        reconstructed. Repeating the same period is idempotent across restarts.
        """
        if not math.isfinite(elapsed_days) or elapsed_days < 0:
            raise ValueError("Invalid financing duration")
        at = timestamp(at)
        start = timestamp(utc(at) - timedelta(days=elapsed_days))
        with self.ledger.transaction() as con:
            self._authorize(con)
            previous = con.execute("SELECT * FROM financing_periods WHERE account=? AND at=?", (self.account_id, at)).fetchone()
            if previous:
                if previous["start_at"] != start or previous["days"] != elapsed_days:
                    raise ValueError("Financing timestamp already belongs to a different interval")
                return float(previous["cost"])
            if con.execute("SELECT 1 FROM financing_periods WHERE account=? AND start_at<? AND at>?", (self.account_id, at, start)).fetchone():
                raise ValueError("Financing intervals cannot overlap")
            s = self._snapshot(con)
            self._advance_clock(con, at)
            self._roll_day(con, at, s["equity"])
            short_value = sum(abs(p["market_value"]) for p in s["positions"] if p["quantity"] < 0)
            cost = (max(0, -s["cash"]) * self.costs.financing_rate + short_value * self.costs.borrow_rate) * elapsed_days / 365
            if not math.isfinite(cost):
                raise ValueError("Financing calculation overflowed")
            con.execute("UPDATE accounts SET cash=cash-? WHERE id=?", (cost, self.account_id))
            con.execute("INSERT INTO financing_periods VALUES(?,?,?,?,?)", (self.account_id, at, start, elapsed_days, cost))
            self.ledger.append_in(con, "financing", {"account": self.account_id, "cost": cost, "days": elapsed_days, "start_at": start}, at)
            self._mark_risk(con, at)
            return cost

    def fills(self) -> list[dict]:
        with self.ledger.transaction() as con:
            return [dict(row) for row in con.execute("SELECT * FROM fills WHERE account=? ORDER BY id", (self.account_id,))]

    def orders(self) -> list[dict]:
        with self.ledger.transaction() as con:
            return [{**dict(row), "payload": json.loads(row["payload"])} for row in con.execute("SELECT * FROM orders WHERE account=? ORDER BY rowid", (self.account_id,))]

    def reconcile(self, observed_positions: dict[str, float], observed_cash: float, tolerance: float = 1e-8) -> dict:
        """Atomic fenced reconciliation; nonfinite observations fail closed."""
        with self.ledger.transaction() as con:
            self._authorize(con)
            state = self._snapshot(con)
            try:
                numeric = isinstance(observed_positions, dict) and math.isfinite(observed_cash) and math.isfinite(tolerance) and tolerance >= 0
                numeric = numeric and all(isinstance(s, str) and s and math.isfinite(q) for s, q in observed_positions.items())
            except (TypeError, ValueError):
                numeric = False
            if numeric:
                expected = {p["symbol"]: p["quantity"] for p in state["positions"]}
                differences = {symbol: observed_positions.get(symbol, 0) - expected.get(symbol, 0) for symbol in expected.keys() | observed_positions.keys() if abs(observed_positions.get(symbol, 0) - expected.get(symbol, 0)) > tolerance}
                cash_difference = observed_cash - state["cash"]
                matched = not differences and abs(cash_difference) <= tolerance
                reason = "" if matched else "reconciliation_mismatch"
            else:
                differences, cash_difference, matched = {}, None, False
                reason = "reconciliation_invalid_observation"
            result = {"matched": matched, "reason": reason, "position_differences": differences,
                      "cash_difference": cash_difference, "source": "supplied_observation", "broker_connection_verified": False}
            self.ledger.append_in(con, "reconciliation", {"account": self.account_id, **result})
            if not matched:
                con.execute("UPDATE accounts SET stopped=1,reason=? WHERE id=?", (reason, self.account_id))
                con.execute("UPDATE orders SET status='cancelled',reason=? WHERE account=? AND status IN ('accepted','partial')", (reason, self.account_id))
                self.ledger.append_in(con, "kill_switch", {"account": self.account_id, "reason": reason, "cancelled_pending": True, "positions_liquidated": False})
            return result


def make_algorithm_broker(path: str | Path, account_id: str = "algorithm_paper",
                          starting_cash: float = 100.0, currency: str = "EUR",
                          costs: CostModel | None = None,
                          max_quote_age_seconds: float = 60.0,
                          holder: str | None = None) -> PaperBroker:
    """Create a PAPER account whose strategic exposure is algorithm controlled.

    No fixed order-notional, symbol, drawdown, daily-loss or spread cap is
    installed. Cash and each asset may reach 100% of equity, after costs.
    Nonnegative cash, no shorts/leverage, dated valid quotes, actual displayed
    depth, immutable account configuration and owner stop remain enforced.
    A new account id is required to change an existing legacy account's policy.
    This factory never submits real orders or alters an installed Qunbit engine.
    """
    limits = PaperRiskLimits(
        max_gross_exposure=1.0, max_leverage=1.0, allow_short=False,
        max_symbol_weight=None, max_drawdown=None, max_daily_loss=None,
        max_spread_bps=None, max_order_notional=None,
        max_participation=1.0, max_quote_age_seconds=max_quote_age_seconds,
    )
    return PaperBroker(path, account_id=account_id, starting_cash=starting_cash,
                       currency=currency, limits=limits, costs=costs, holder=holder)


def execution_schedule(quantity: float, periods: int, volumes: list[float] | None = None) -> np.ndarray:
    """TWAP when volumes omitted, expected-volume VWAP otherwise. No order placement."""
    if not math.isfinite(quantity) or quantity <= 0 or periods < 1:
        raise ValueError("Positive quantity and number of periods required")
    values = np.ones(periods) if volumes is None else np.asarray(volumes, dtype=float)
    if values.shape != (periods,) or not np.isfinite(values).all() or (values < 0).any() or values.sum() <= 0:
        raise ValueError("Invalid volume profile")
    return quantity * values / values.sum()


def route_paper_order(offers: list[dict], quantity: float, symbol: str, side: str = "buy") -> dict:
    """Rank equivalent-instrument simulated offers using explicit total costs."""
    if side not in ("buy", "sell") or not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("Invalid routing request")
    candidates = []
    for offer in offers:
        if offer.get("symbol") != symbol or offer.get("available_quantity", 0) < quantity or not offer.get("healthy", False):
            continue
        price = float(offer["ask"] if side == "buy" else offer["bid"])
        fees = float(offer.get("commission", 0)) + float(offer.get("fx_cost", 0)) + float(offer.get("counterparty_penalty", 0))
        cost = quantity * price * (1 if side == "buy" else -1) + fees
        if not math.isfinite(cost):
            continue
        candidates.append({**offer, "total_effective_cost": cost})
    if not candidates:
        raise ValueError("No healthy equivalent paper route with sufficient liquidity")
    return min(candidates, key=lambda x: (x["total_effective_cost"], x.get("latency_ms", math.inf)))


def microcapital_check(cash: float, price: float, minimum_quantity: float, round_trip_cost: float, max_cost_fraction: float = 0.01) -> dict:
    if not all(math.isfinite(x) for x in (cash, price, minimum_quantity, round_trip_cost, max_cost_fraction)) or cash <= 0 or price <= 0 or minimum_quantity <= 0 or round_trip_cost < 0 or not 0 <= max_cost_fraction <= 1:
        raise ValueError("Invalid MicroCapital inputs")
    feasible = minimum_quantity * price + round_trip_cost <= cash and round_trip_cost / cash <= max_cost_fraction
    return {"feasible": feasible, "decision": "eligible_for_paper_risk_check" if feasible else "cash", "minimum_notional": minimum_quantity * price, "cost_fraction": round_trip_cost / cash}

