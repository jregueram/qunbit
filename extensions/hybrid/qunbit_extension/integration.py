"""Explicit versioned integration boundary for a future Qunbit host.

This module does not scan, import or overwrite an existing Qunbit installation.
Legacy functions are registered by the owner/host only after source review.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np
import pandas as pd

from . import API_VERSION, __version__
from .backtesting import json_safe
from .data import validate_ohlcv
from .indicators import compute_indicators
from .portfolio import optimize_weights
from .risk import exposure_report, historical_var_cvar
from .strategies import generate_signals


class LegacyRegistry:
    def __init__(self):
        self._functions: dict[str, tuple[Callable, dict]] = {}

    def register(self, name: str, function: Callable, *, source_version: str, input_schema: dict, output_schema: dict):
        if not name.startswith("qunbit.original.") or name in self._functions or not callable(function) or not source_version:
            raise ValueError("Unique qunbit.original.* name, callable and source version required")
        if not input_schema or not output_schema:
            raise ValueError("Explicit input/output contracts required")
        self._functions[name] = (function, {"source_version": source_version, "input_schema": input_schema, "output_schema": output_schema})

    def call(self, name: str, payload: dict):
        if name not in self._functions:
            raise RuntimeError("Original Qunbit function has not been supplied and registered")
        function, _ = self._functions[name]
        return function(payload)

    def describe(self) -> dict:
        return {name: metadata for name, (_, metadata) in self._functions.items()}


class QunbitExtension:
    """Pure analytical entry points; the host retains execution authority."""
    def __init__(self):
        self.legacy = LegacyRegistry()

    def describe(self) -> dict:
        from .original_bridge import original_manifest
        original = original_manifest()
        return {"name": "Qunbit Extension", "version": __version__, "api": API_VERSION,
                "mode": "research_and_paper", "live_order_routes": False,
                "original_qunbit_source_received": original.get("source_available", False),
                "original_source_preservation": original,
                "original_functions": self.legacy.describe(),
                "namespace": "qunbit_extension", "integration_into_existing_qunbit_verified": False}

    def analyze(self, frame: pd.DataFrame, *, strategy: str = "trend", params: dict | None = None,
                symbol: str = "ASSET", as_of: str | None = None) -> dict:
        from .contracts import utc
        data = frame.copy()
        if as_of:
            cutoff = utc(as_of)
            data = data.loc[data.index <= cutoff]
            if "available_at" in data:
                data = data.loc[pd.to_datetime(data.available_at, utc=True) <= cutoff]
        validate_ohlcv(data)
        features = compute_indicators(data)
        proposals = generate_signals(data, strategy, params, symbol)
        latest = features.iloc[-1].to_dict()
        return json_safe({"schema": API_VERSION, "symbol": symbol, "as_of": data.index[-1].isoformat(),
                          "features": latest, "proposals": [proposal.to_dict() for proposal in proposals],
                          "execution_authorized": False})

    def allocate(self, returns, *, method: str = "mean_variance", **kwargs) -> dict:
        values = np.asarray(returns, dtype=float)
        if values.ndim != 2 or not 2 <= values.shape[0] <= 100000 or not 1 <= values.shape[1] <= 100:
            raise ValueError("Returns must be a bounded time-by-asset matrix")
        weights = optimize_weights(values, method, **kwargs)
        portfolio = values @ weights
        return json_safe({"schema": API_VERSION, "method": method, "weights": weights,
                          "risk": historical_var_cvar(portfolio), "exposure": exposure_report(weights),
                          "training_sample_rows": len(values), "evaluation": "in_sample_description",
                          "execution_authorized": False, "profitability_proven": False})


def propose_for_existing_qunbit(prices: pd.DataFrame, *, account: dict, quantum_enabled: bool = True,
                               allocation_control: str = "algorithm") -> dict:
    """Algorithm-controlled proposal; historical fixed caps are optional reference only.

    Account monetary fields are integer CHF cents. The algorithm profile routes to
    the separate paper executor with available cash/inventory, costs, valid quotes,
    liquidity and owner-stop checks. Original strategic caps and session vetoes are
    consulted only when legacy_reference is selected explicitly.
    """
    from .hybrid import HybridConfig, HybridInvestmentAlgorithm
    from .original_bridge import OriginalQunbitBridge
    from .risk import RiskLimits
    from .contracts import utc
    if allocation_control not in ("algorithm", "legacy_reference"):
        raise ValueError("Unknown allocation control profile")
    required = {"equity_cents", "cash_cents", "as_of", "data_age_seconds", "halted"}
    if allocation_control == "legacy_reference":
        required |= {"peak_cents", "day_open_cents", "session"}
    if not required.issubset(account):
        raise ValueError("Missing account fields: " + ", ".join(sorted(required.difference(account))))
    for key in ("equity_cents", "cash_cents"):
        if type(account[key]) is not int or account[key] < 0:
            raise ValueError("Original monetary state must use nonnegative integer CHF cents")
    if prices.index[-1] > utc(account["as_of"]):
        raise ValueError("Price observations after original account decision time")
    if type(account["halted"]) is not bool:
        raise ValueError("Original halted flag must be boolean")
    if allocation_control == "legacy_reference" and account["session"].get("day") != utc(account["as_of"]).date().isoformat():
        raise ValueError("Original risk session must correspond to the current decision UTC day")
    previous_weights = account.get("current_weights")
    if isinstance(previous_weights, dict):
        if set(previous_weights) != set(map(str, prices.columns)):
            raise ValueError("current_weights must identify every asset in prices")
        previous_weights = [previous_weights[str(symbol)] for symbol in prices]
    if allocation_control == "algorithm":
        if previous_weights is None:
            if account["cash_cents"] != account["equity_cents"]:
                raise ValueError("current_weights required when the account already holds assets")
            previous_weights = np.zeros(len(prices.columns))
        weights = np.asarray(previous_weights, dtype=float)
        if weights.shape != (len(prices.columns),) or not np.isfinite(weights).all() or (weights < 0).any():
            raise ValueError("current_weights must be a finite nonnegative vector matching prices")
        if account["equity_cents"] > 0 and abs(float(weights.sum()) + account["cash_cents"] / account["equity_cents"] - 1) > 2 / account["equity_cents"] + 1e-8:
            raise ValueError("current_weights, cash and equity must describe the same account valuation")
    config = HybridConfig(quantum_enabled=quantum_enabled,
                          cash_buffer=0.60 if allocation_control == "legacy_reference" else 0.0,
                          transaction_cost_bps=account.get("fee_bps", 0.0),
                          cash_rate=account.get("cash_rate", 0.0),
                          allocation_control=allocation_control)
    limits = None
    if allocation_control == "legacy_reference":
        limits = RiskLimits(max_drawdown=.10, max_daily_loss=.05, max_gross_exposure=.40,
                            max_position_weight=.25, max_data_age_seconds=60,
                            max_order_notional=account["equity_cents"] / 100 * .15)
    result = HybridInvestmentAlgorithm(config, limits).propose(
        prices, equity=account["equity_cents"] / 100, peak_equity=account.get("peak_cents", account["equity_cents"]) / 100,
        day_start_equity=account.get("day_open_cents", account["equity_cents"]) / 100,
        data_age_seconds=account["data_age_seconds"], manual_stop=bool(account["halted"]),
        previous_weights=previous_weights)
    if allocation_control == "algorithm":
        from .original_bridge import original_manifest
        result.update({"compatibility_profile": "Qunbit_beta4_algorithm_controlled",
                       "proposal_eligible_for_algorithm_execution": result["risk_decision"]["allowed"],
                       "fixed_buy_sell_caps_applied": False, "fixed_40_percent_exposure_applied": False,
                       "fixed_60_percent_chf_reserve_applied": False,
                       "fixed_session_drawdown_veto_applied": False,
                       "optimization_cost_bps": config.transaction_cost_bps,
                       "optimization_cost_source": "supplied_account_fee_bps" if "fee_bps" in account else "unspecified_assumed_zero_for_research",
                       "original_code_modified": False, "original_source_preserved": original_manifest(),
                       "allocation_control": "algorithm", "original_functions_loaded": result["original_qunbit_functions_loaded"],
                       "remaining_execution_checks": ["observed executable quote", "available inventory and cash including fees", "lot and tick sizes", "idempotency and single authority", "owner stop"],
                       "host_integration_required": "Route proposals to the algorithm-controlled paper executor; legacy fixed gates are reference only",
                       "execution_authorized": False})
        return result
    bridge = OriginalQunbitBridge()
    loss = bridge.call("risk_loss_limit", {"equity": account["equity_cents"], "peak": account["peak_cents"], "day_open": account["day_open_cents"]})
    cash_after = math_ceil_cents(account["equity_cents"] * result["proposed_cash_weight"])
    session = bridge.call("portfolio_session_gate", {"session": account["session"], "equity": account["equity_cents"],
                          "projected": account["equity_cents"], "cash_after": cash_after, "side": "buy",
                          "at": utc(account["as_of"]).timestamp(), "current_cash": account["cash_cents"]})
    verdicts = [v for v in (loss["result"]["veto"], session["result"]["veto"]) if v]
    approved = result["risk_decision"]["allowed"] and not verdicts
    result.update({"compatibility_profile": "original_Qunbit_CHF_reserve_and_session_veto",
                   "original_loss_check": loss, "original_session_check": session,
                   "proposal_eligible_for_original_order_gates": approved,
                   "original_functions_loaded": True, "original_qunbit_functions_loaded": True,
                   "original_code_modified": False, "original_session_needs_persistence_by_host": True,
                   "remaining_original_order_gates": ["fresh observed book and depth", "minimum lot and total fees", "15 percent ticket cap", "25 percent asset cap", "QPU verdict policy and expiry", "execution authority and original ledger"],
                   "execution_authorized": False})
    return result


def math_ceil_cents(value):
    import math
    return math.ceil(value - 1e-8)

