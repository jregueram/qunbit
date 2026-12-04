"""Causal bar-based paper evaluation and observed-quote replay.

Bar backtests use explicit spread/slippage and a volume participation proxy.
Those proxies are assumptions, not reconstructed order-book observations.
"""
from __future__ import annotations

from dataclasses import asdict
import math
from pathlib import Path
import tempfile

import numpy as np
import pandas as pd

from .contracts import CostModel, Instrument, Order, PaperRiskLimits, Quote
from .data import validate_ohlcv
from .execution import PaperBroker
from .strategies import generate_signals
from .validation import performance_metrics


def json_safe(value):
    """Strict JSON: undefined statistics become null, never nonstandard NaN/Inf."""
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, np.ndarray)):
        return [json_safe(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return float(value) if math.isfinite(float(value)) else None
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return value


def backtest_bars(frame: pd.DataFrame, *, strategy: str = "trend", params: dict | None = None,
                  initial_cash: float = 100.0, target_fraction: float | None = None,
                  warmup: int = 60, spread_bps: float = 4.0,
                  costs: CostModel | None = None, limits: PaperRiskLimits | None = None,
                  ledger_path: str | Path | None = None, account_id: str = "backtest",
                  data_kind: str = "historical", source: str = "supplied_csv",
                  periods_per_year: int = 252) -> dict:
    """Long/cash bar strategy, decisions at close and fills at a later bar close.

    No fitted model is reused across future observations. A quote signal at t can
    never trade at t. Positions remain marked at final close; no fictional final
    liquidation is charged. Pending final orders are explicitly reported.
    """
    validate_ohlcv(frame)
    if strategy not in {"trend", "mean_reversion", "momentum"}:
        raise ValueError("This single-asset long/cash market-order runner supports only trend, mean_reversion and momentum; other proposal types require a strategy-specific replay")
    if not isinstance(warmup, (int, np.integer)):
        raise ValueError("warmup must be an integer number of bars")
    if (target_fraction is not None and not 0 < target_fraction <= 1) or warmup < 2 or len(frame) <= warmup + 2 or not 0 <= spread_bps < 10000:
        raise ValueError("Invalid allocation, warmup, sample size or spread")
    if data_kind not in ("synthetic", "historical", "delayed") or not source:
        raise ValueError("Explicit source and data kind required")
    cost_model = costs or CostModel()
    risk_limits = limits or PaperRiskLimits(max_quote_age_seconds=86400 * 4)
    temporary = tempfile.TemporaryDirectory() if ledger_path is None else None
    path = Path(temporary.name) / "paper.sqlite" if temporary else Path(ledger_path)
    if path.exists():
        # A replay must not silently add an alternative history to an old account.
        from .persistence import Ledger
        with Ledger(path).transaction() as con:
            if con.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone():
                raise ValueError("Use a new account id or ledger file for each independent backtest")
    symbol = "BACKTEST_ASSET"
    equity, signal_count, rejected = [], 0, 0
    target_history = []
    if target_fraction is None and limits is None:
        from .adaptive_control import make_algorithm_broker
        broker_instance = make_algorithm_broker(path, account_id=account_id, starting_cash=initial_cash,
                                               costs=cost_model, max_quote_age_seconds=86400 * 4)
        risk_limits = broker_instance.limits
    else:
        broker_instance = PaperBroker(path, account_id, initial_cash, limits=risk_limits, costs=cost_model)
    with broker_instance as broker:
        instrument = Instrument(symbol)
        broker.register_instrument(instrument)
        for i, (at, row) in enumerate(frame.iterrows()):
            # Availability checks prohibit a revised/delayed bar from being used at its event time.
            if "available_at" in frame and pd.Timestamp(row.available_at) > at:
                raise ValueError("Delayed bars require quote replay aligned by actual availability")
            quote = Quote(symbol, at.isoformat(), float(row.close) * (1 - spread_bps / 20000),
                          float(row.close) * (1 + spread_bps / 20000), float(row.volume), float(row.volume),
                          source=f"{data_kind}:bar_proxy:{source}")
            broker.on_quote(quote)
            state = broker.snapshot()
            equity.append({"timestamp": at.isoformat(), "equity": state["equity"], "cash": state["cash"], "stopped": bool(state["stopped"])})
            if i < warmup:
                continue
            proposals = generate_signals(frame.iloc[: i + 1], strategy, params, symbol)
            if target_fraction is None:
                from .adaptive_control import optimize_dynamic_allocation
                known_returns = frame.close.iloc[: i + 1].pct_change().dropna().iloc[-warmup:].to_numpy()
                held_weight = sum(p["market_value"] for p in state["positions"]) / state["equity"]
                dynamic = optimize_dynamic_allocation(
                    [float(np.mean(known_returns))], [[float(np.var(known_returns, ddof=1))]],
                    previous_weights=[held_weight],
                    fee_bps=cost_model.commission_bps + cost_model.slippage_bps + spread_bps / 2,
                    risk_aversion=5)
                chosen_fraction = float(dynamic["weights"][0])
            else:
                chosen_fraction = target_fraction
            target_history.append({"timestamp": at.isoformat(), "target_fraction": chosen_fraction})
            current = sum(p["quantity"] for p in state["positions"])
            for proposal in proposals:
                if proposal.symbol != symbol:
                    raise ValueError("Multi-leg strategy requires observed multi-asset replay, not this single-asset runner")
                # This runner sizes a long/cash target; proposal-dependent sizing is explicit.
                target = state["equity"] * chosen_fraction / quote.ask if proposal.side == "buy" else 0.0
                difference = target - current
                if difference > 0:
                    estimated_price = quote.ask * (1 + cost_model.slippage_bps / 10000)
                    proportional = cost_model.commission_bps / 10000
                    affordable = min(max(0, state["cash"] - cost_model.minimum_commission) / estimated_price,
                                     state["cash"] / (estimated_price * (1 + proportional)))
                    difference = min(difference, affordable)
                quantity = math.floor(abs(difference) / instrument.quantity_step) * instrument.quantity_step
                if quantity < instrument.min_quantity:
                    continue
                side = "buy" if difference > 0 else "sell"
                pending = any(o["status"] in ("accepted", "partial") for o in broker.orders())
                if pending:
                    continue
                order = Order(f"{account_id}-{i}-{signal_count}", symbol, side, quantity, at.isoformat(), strategy=strategy)
                result = broker.submit(order, quote)
                signal_count += 1
                rejected += int(result["status"] == "rejected")
        final = broker.snapshot()
        fills = broker.fills()
        orders = broker.orders()
        audit = broker.ledger.verify()
    curve = np.array([initial_cash] + [e["equity"] for e in equity], dtype=float)
    if (curve <= 0).any():
        raise RuntimeError("Insolvency requires explicit resolution; cannot compute ordinary return metrics")
    returns = np.diff(curve) / curve[:-1]
    baseline = np.ones(len(frame)) * initial_cash
    # Static reference starts at the first possible fill; it is not risk matched.
    start = warmup + 1
    if start < len(frame):
        entry = float(frame.close.iloc[start]) * (1 + spread_bps / 20000) * (1 + cost_model.slippage_bps / 10000)
        allocation = initial_cash * (target_fraction if target_fraction is not None else 0.4)
        # Solve the total cash budget including proportional OR minimum commission.
        notional = min(allocation / (1 + cost_model.commission_bps / 10000),
                       allocation - cost_model.minimum_commission)
        quantity = math.floor(max(0, notional) / entry / instrument.quantity_step) * instrument.quantity_step
        if quantity >= instrument.min_quantity:
            spent = quantity * entry
            fee = max(cost_model.minimum_commission, spent * cost_model.commission_bps / 10000)
            baseline[start:] = initial_cash - spent - fee + quantity * frame.close.iloc[start:].to_numpy()
    baseline_returns = np.diff(np.r_[initial_cash, baseline]) / np.r_[initial_cash, baseline[:-1]]
    result = {
        "evaluation": "synthetic_test" if data_kind == "synthetic" else "historical_backtest",
        "mode": "PAPER", "source": source, "strategy": strategy, "parameters": params or {},
        "initial_cash": initial_cash, "final_equity": final["equity"], "metrics": performance_metrics(returns, periods_per_year=periods_per_year),
        "benchmark_static_allocation": performance_metrics(baseline_returns, periods_per_year=periods_per_year),
        "benchmark_cash_total_return": 0.0, "signal_count": signal_count, "rejected_orders": rejected,
        "fills": fills, "fill_count": len(fills), "total_commission": sum(f["commission"] for f in fills),
        "orders": orders, "equity_curve": equity, "final_account": final, "audit": audit,
        "allocation_control": "algorithm" if target_fraction is None else "explicit_fixed_research_fraction",
        "target_history": target_history,
        "max_algorithm_target_fraction": max((r["target_fraction"] for r in target_history), default=None),
        "assumptions": {"price_model": "next observed bar close", "spread_bps": spread_bps, "costs": asdict(cost_model),
                        "liquidity": "bar volume proxy, not observed depth", "risk_limits": asdict(risk_limits),
                        "target_fraction": target_fraction, "warmup_bars": warmup, "periods_per_year": periods_per_year,
                        "benchmark_fixed_fraction": target_fraction if target_fraction is not None else 0.4,
                        "benchmark_risk_matched": False,
                        "optimizer_costs": "commission_bps + slippage_bps + half spread; minimum commission enforced by executor",
                        "final_positions": "marked; not liquidated", "taxes": "excluded", "corporate_actions": "caller-provided adjustments", "survivorship_bias_verified": False,
                        "static_benchmark": "cash-budgeted one-time fractional allocation; excludes order-depth/risk-veto constraints"},
        "profitability_proven": False, "live_trading": False,
    }
    if temporary:
        temporary.cleanup()
    return json_safe(result)


def replay_quotes(broker: PaperBroker, quotes: list[Quote], decision_function=None) -> dict:
    """Arrival-time replay. Callback sees only the observed prefix, including delays.

    Orders must use the current available_at timestamp. The broker persists and
    enforces monotonic arrival/decision time across symbols and restarts.
    """
    visible = []
    outcomes = []
    for quote in quotes:
        fills = broker.on_quote(quote)
        visible.append(quote)
        if decision_function:
            proposals = decision_function(tuple(visible), broker.snapshot())
            for order in proposals:
                if pd.Timestamp(order.created_at) != pd.Timestamp(quote.available_at or quote.at):
                    raise ValueError("Replay order must use the current availability/observation timestamp")
                broker.submit(order, quote)
        outcomes.append({"at": quote.available_at or quote.at, "quote_event_at": quote.at,
                         "fills": fills, "equity": broker.snapshot()["equity"]})
    return {"mode": "PAPER_REPLAY", "observations": len(quotes), "outcomes": outcomes, "audit": broker.ledger.verify(), "live_trading": False}


def shadow_evaluate(signals: list[dict], prices: pd.Series, horizon: int = 1) -> list[dict]:
    """Mark hypothetical signals using later observed prices, without calling them fills."""
    if not isinstance(horizon, (int, np.integer)) or horizon < 1 or not isinstance(prices.index, pd.DatetimeIndex) or prices.index.tz is None or prices.index.hasnans or prices.index.has_duplicates or not prices.index.is_monotonic_increasing:
        raise ValueError("Invalid shadow horizon or price chronology")
    if not np.isfinite(prices.to_numpy(dtype=float)).all() or (prices <= 0).any():
        raise ValueError("Shadow prices must be finite and positive")
    results = []
    for signal in signals:
        from .contracts import utc
        location = prices.index.get_indexer([pd.Timestamp(utc(signal["at"]))])[0]
        if location < 0 or location + horizon >= len(prices):
            results.append({**signal, "status": "label_not_mature", "counterfactual": True})
            continue
        direction = {"buy": 1, "sell": -1, "hold": 0, "abstain": 0}[signal["action"]]
        outcome = direction * (float(prices.iloc[location + horizon]) / float(prices.iloc[location]) - 1)
        results.append({**signal, "status": "mature", "counterfactual": True, "gross_mark_return": outcome, "executable_fill_verified": False})
    return results

