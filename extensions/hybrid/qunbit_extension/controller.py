"""Connect causal hybrid proposals to the independent algorithm PAPER executor.

No live order route exists. Quotes enter through ``observe`` before a decision;
orders can fill only on later market events. A rebalance that requires sales
submits sales only. Invoke ``rebalance`` again with current observations after
those fills to fund purchases from actual cash, never expected sale proceeds.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import math

import numpy as np
import pandas as pd

from .adaptive_control import check_dynamic_feasibility, plan_dynamic_rebalance
from .backtesting import json_safe
from .contracts import Instrument, Order, Quote, timestamp, utc
from .execution import PaperBroker
from .hybrid import HybridConfig, HybridInvestmentAlgorithm


class AlgorithmPaperController:
    """One controller owns one long/cash PAPER account and its hybrid model.

    Supply a broker created by ``make_algorithm_broker`` and instruments quoted
    in its account currency. The controller registers that immutable metadata.
    ``algorithm`` is optional and must use allocation_control="algorithm".
    Its transaction-cost input is refreshed from broker commission/slippage and
    current half-spreads; minimum commissions are enforced in monetary sizing.
    Historical price rows must already have been available to the caller; this
    boundary rejects rows later than the decision but cannot invent provenance.
    """

    def __init__(self, broker: PaperBroker, instruments: list[Instrument],
                 algorithm: HybridInvestmentAlgorithm | None = None):
        caps = ("max_order_notional", "max_symbol_weight", "max_drawdown",
                "max_daily_loss", "max_spread_bps")
        if any(getattr(broker.limits, key) is not None for key in caps):
            raise ValueError("Controller requires make_algorithm_broker without strategic caps")
        if broker.limits.allow_short or broker.limits.max_leverage != 1:
            raise ValueError("Controller requires a self-financing long/cash account")
        if broker.limits.max_gross_exposure != 1 or broker.limits.max_participation != 1:
            raise ValueError("Controller requires full solvency-budget exposure and observed-book participation, both set to 1")
        self.broker = broker
        self.instruments = {item.symbol: item for item in instruments}
        if len(self.instruments) != len(instruments) or not 2 <= len(instruments) <= 12:
            raise ValueError("Supply 2..12 unique instruments for the hybrid model")
        if any(item.currency != broker.snapshot()["currency"] for item in instruments):
            raise ValueError("All instruments must use the PAPER account currency")
        self.algorithm = algorithm or HybridInvestmentAlgorithm(HybridConfig())
        if self.algorithm.config.allocation_control != "algorithm":
            raise ValueError("Controller cannot execute the legacy_reference allocation profile")
        self.quotes: dict[str, Quote] = {}
        for item in instruments:
            broker.register_instrument(item)

    def observe(self, quote: Quote) -> list[dict]:
        """Record an observed quote and let already-submitted orders match it."""
        if quote.symbol not in self.instruments:
            raise ValueError("Quote is outside the controller's instrument universe")
        fills = self.broker.on_quote(quote)
        self.quotes[quote.symbol] = quote
        return fills

    def cancel_pending(self) -> list[str]:
        """Cancel this controller's pending orders without liquidating holdings."""
        cancelled = []
        for order in self.broker.orders():
            if order["status"] in ("accepted", "partial") and order["payload"]["strategy"] == "hybrid_controller":
                self.broker.cancel(order["id"])
                cancelled.append(order["id"])
        return cancelled

    def stop(self, reason: str = "owner_request") -> None:
        """Persist the owner stop and cancel pending orders; never auto-resume."""
        self.broker.stop(reason, cancel_open_orders=True)

    def rebalance(self, prices: pd.DataFrame, *, at: str | None = None,
                  decision_id: str | None = None) -> dict:
        """Propose and submit one batch, using current holdings and actual cash.

        With no ``at``, use the broker's latest observed clock. Repeated decision
        ids cannot recreate orders, including after cancellation or restart.
        Any pending order in the account defers a new rebalance. A partially
        submitted batch retried after interruption is reported, not duplicated.
        Sales and purchases belong to separate calls separated by sale fills.
        """
        state = self.broker.snapshot()
        if state["stopped"]:
            self.cancel_pending()
            return {"status": "owner_or_account_stopped", "orders": [], "proposal": None,
                    "live_trading": False}
        decision_at = timestamp(at or state["observed_at"])
        if state["observed_at"] and utc(decision_at) < utc(state["observed_at"]):
            raise ValueError("Decision cannot precede the account observation clock")
        if (not isinstance(prices, pd.DataFrame) or not isinstance(prices.index, pd.DatetimeIndex)
                or prices.index.tz is None or prices.empty or prices.index.hasnans
                or prices.index.has_duplicates or not prices.index.is_monotonic_increasing
                or prices.index[-1] > utc(decision_at)):
            raise ValueError("Use sorted, unique, aware historical prices available by the decision")
        assets = list(prices.columns)
        if set(assets) != set(self.instruments) or len(assets) != len(self.instruments):
            raise ValueError("Price columns must match the controller's instrument universe")
        if any(p["symbol"] not in self.instruments for p in state["positions"]):
            raise ValueError("Account has holdings outside the modeled universe")
        ages = []
        for symbol in assets:
            quote = self.quotes.get(symbol)
            if quote is None or utc(quote.available_at) > utc(decision_at):
                raise ValueError("Every asset needs an observed, already-available quote")
            age = (utc(decision_at) - utc(quote.at)).total_seconds()
            if age < 0 or age > self.broker.limits.max_quote_age_seconds:
                raise ValueError("Every asset needs a current, nonfuture quote")
            ages.append(age)
        if decision_id is not None and (not isinstance(decision_id, str) or not decision_id.strip()):
            raise ValueError("decision_id must be a nonempty string")
        key = hashlib.sha256(f"{self.broker.account_id}|{decision_id or decision_at}".encode()).hexdigest()[:24]
        prefix = f"hybrid-{key}-"
        existing = self.broker.orders()
        repeated = [order for order in existing if order["id"].startswith(prefix)]
        if repeated:
            return {"status": "already_processed", "orders": repeated, "proposal": None,
                    "decision_id": decision_id or decision_at, "live_trading": False}
        pending = [order for order in existing if order["status"] in ("accepted", "partial")]
        if pending:
            return {"status": "pending_orders", "orders": [], "pending_order_ids": [o["id"] for o in pending],
                    "proposal": None, "live_trading": False}
        holdings = {p["symbol"]: p for p in state["positions"]}
        previous = np.array([holdings.get(symbol, {}).get("market_value", 0.0) / state["equity"]
                             for symbol in assets]) if state["equity"] > 0 else np.zeros(len(assets))
        half_spread_bps = float(np.mean([(self.quotes[s].ask - self.quotes[s].bid)
                                        / (2 * self.quotes[s].mid) * 10000 for s in assets]))
        estimate_bps = self.broker.costs.commission_bps + self.broker.costs.slippage_bps + half_spread_bps
        self.algorithm.config = replace(self.algorithm.config, transaction_cost_bps=estimate_bps)
        proposal = self.algorithm.propose(
            prices, equity=state["equity"], peak_equity=state["peak"],
            day_start_equity=state["day_equity"], data_age_seconds=max(ages),
            manual_stop=False, previous_weights=previous,
        )
        if proposal["assets"] != list(map(str, assets)):
            raise ValueError("Hybrid proposal asset ordering does not match the price matrix")
        weights = np.asarray(proposal["proposed_weights"], dtype=float)
        if weights.shape != previous.shape:
            raise ValueError("Hybrid proposal has incompatible target weights")
        feasible = check_dynamic_feasibility(
            weights, proposal["proposed_cash_weight"], equity=state["equity"],
            data_age_seconds=max(ages), max_data_age_seconds=self.broker.limits.max_quote_age_seconds,
        )
        if not feasible["allowed"] or not proposal["risk_decision"]["allowed"]:
            return json_safe({"status": "proposal_blocked", "orders": [], "proposal": proposal,
                              "feasibility": feasible, "live_trading": False})
        plan = plan_dynamic_rebalance(previous, weights, state["equity"],
                                      fee_bps=self.broker.costs.commission_bps,
                                      slippage_bps=self.broker.costs.slippage_bps + half_spread_bps)
        changes = []
        for i, symbol in enumerate(assets):
            inst, quote = self.instruments[symbol], self.quotes[symbol]
            held = holdings.get(symbol, {}).get("quantity", 0.0)
            desired = weights[i] * plan["post_equity"] / (quote.mid * inst.multiplier)
            delta = desired - held
            side = "buy" if delta > 0 else "sell"
            raw = abs(delta) if side == "buy" else min(abs(delta), held)
            quantity = math.floor((raw + 1e-12) / inst.quantity_step) * inst.quantity_step
            if quantity + 1e-12 >= inst.min_quantity:
                changes.append((symbol, side, quantity))
        has_sales = any(side == "sell" for _, side, _ in changes)
        batch = [change for change in changes if change[1] == ("sell" if has_sales else "buy")]
        cash_budget = max(0.0, state["cash"])
        submitted = []
        for symbol, side, quantity in batch:
            inst, quote = self.instruments[symbol], self.quotes[symbol]
            price = (quote.ask if side == "buy" else quote.bid) * (
                1 + self.broker.costs.slippage_bps / 10000 * (1 if side == "buy" else -1))
            unit_value = price * inst.multiplier
            proportional = self.broker.costs.commission_bps / 10000
            if side == "buy":
                affordable = min(max(0, cash_budget - self.broker.costs.minimum_commission) / unit_value,
                                 cash_budget / (unit_value * (1 + proportional)))
                quantity = min(quantity, math.floor(affordable / inst.quantity_step) * inst.quantity_step)
                if quantity + 1e-12 < inst.min_quantity:
                    continue
            ident = prefix + hashlib.sha256(symbol.encode()).hexdigest()[:12] + "-" + side
            order = Order(ident, symbol, side, quantity, decision_at, strategy="hybrid_controller")
            result = self.broker.submit(order, quote)
            submitted.append(result)
            if side == "buy" and result["status"] in ("accepted", "partial"):
                notional = quantity * unit_value
                cash_budget -= notional + max(self.broker.costs.minimum_commission, notional * proportional)
        return json_safe({"status": "sales_submitted" if has_sales else "purchases_submitted" if submitted else "at_target_or_below_lot",
                          "decision_id": decision_id or decision_at, "decision_at": decision_at,
                          "proposal": proposal, "orders": submitted,
                          "purchases_deferred_until_sales_fill": has_sales,
                          "estimated_one_way_cost_bps": estimate_bps,
                          "cash_available_before_orders": state["cash"],
                          "live_trading": False})
