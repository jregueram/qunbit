"""One composable entry point for analysis, prediction, allocation and risk veto.

Methods with incompatible assumptions are selectable, not all forced into a single
vote. The object emits proposals only. Optional modules are named in the catalogue.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

from .backtesting import json_safe
from .portfolio import mean_variance_weights, cvar_weights
from .risk import RiskLimits, check_risk, historical_var_cvar, exposure_report
from .governance import contagion_graph


@dataclass(frozen=True)
class HybridConfig:
    training_window: int = 120
    quantum_enabled: bool = True
    quantum_feature_method: str = "pqfm"
    quantum_weight: float = 0.25
    n_qubits: int = 4
    risk_aversion: float = 5.0
    transaction_cost_bps: float = 0.0
    cash_rate: float = 0.0
    cash_buffer: float = 0.0  # used only by the explicit legacy_reference profile
    allocation_method: str = "mean_variance"
    allocation_control: str = "algorithm"
    original_features_enabled: bool = True
    seed: int = 7

    def __post_init__(self):
        if self.training_window < 30 or not 1 <= self.n_qubits <= 8:
            raise ValueError("Training window >=30 and 1..8 simulated qubits required")
        if (not all(np.isfinite(v) for v in (self.quantum_weight, self.cash_buffer, self.risk_aversion,
                                             self.transaction_cost_bps, self.cash_rate))
                or not 0 <= self.quantum_weight <= 1 or not 0 <= self.cash_buffer < 1
                or self.risk_aversion < 0 or self.transaction_cost_bps < 0):
            raise ValueError("Invalid blend, cash buffer or risk aversion")
        if self.quantum_feature_method not in ("pqfm", "qrc", "hyperbolic"):
            raise ValueError("Unknown quantum feature method")
        if self.allocation_method not in ("mean_variance", "cvar"):
            raise ValueError("Unknown allocation method")
        if self.allocation_control not in ("algorithm", "legacy_reference"):
            raise ValueError("Unknown allocation control profile")
        if self.allocation_control == "algorithm" and self.allocation_method != "mean_variance":
            raise ValueError("Dynamic cash allocation currently uses mean_variance; standalone CVaR remains available separately")


class HybridInvestmentAlgorithm:
    def __init__(self, config: HybridConfig | None = None, limits: RiskLimits | None = None):
        self.config = config or HybridConfig()
        self.limits = limits or RiskLimits()

    def propose(self, prices: pd.DataFrame, *, equity: float, peak_equity: float,
                day_start_equity: float, data_age_seconds: float = 0.0,
                manual_stop: bool = False, previous_weights=None) -> dict:
        if not isinstance(prices.index, pd.DatetimeIndex) or prices.index.tz is None or prices.index.has_duplicates or not prices.index.is_monotonic_increasing:
            raise ValueError("Sorted unique aware price timestamps required")
        if prices.shape[0] < self.config.training_window + 22 or not 1 <= prices.shape[1] <= 12:
            raise ValueError("Need training_window+22 price observations for 1..12 assets")
        if not np.isfinite(prices.to_numpy(dtype=float)).all() or (prices <= 0).any().any():
            raise ValueError("Prices must be finite and positive; missing data must be resolved explicitly")
        if len(set(prices.columns)) != prices.shape[1]:
            raise ValueError("Asset names must be unique")
        returns = prices.pct_change()
        original_features = None
        if self.config.original_features_enabled:
            from .original_bridge import OriginalQunbitBridge
            spacing = np.median(np.diff(prices.index.asi8)) / 1e9
            original_features = OriginalQunbitBridge().call("strategy_features", {
                "prices": {str(symbol): prices[symbol].tolist() for symbol in prices},
                "daily_closes": bool(20 * 3600 <= spacing <= 28 * 3600)})
        forecasts, details, routes = [], {}, []
        for symbol in prices:
            r = returns[symbol]
            features = pd.DataFrame({"r1": r, "r5": prices[symbol].pct_change(5),
                                     "mean20": r.rolling(20).mean(), "vol20": r.rolling(20).std()}, index=prices.index)
            if original_features is not None:
                original = original_features["result"]["features"][str(symbol)]
                features["qunbit_momentum"] = original["momentum"]
                features["qunbit_weekly_trend"] = original["weekly_trend"]
                features["qunbit_weekly_known"] = np.asarray(original["weekly_known"], dtype=float)
            # At row t the target is r[t+1]. The final row is never used for fit.
            target = r.shift(-1)
            training = features.iloc[:-1].join(target.rename("target")).dropna().iloc[-self.config.training_window:]
            scaler = StandardScaler().fit(training.drop(columns="target"))
            train_x = scaler.transform(training.drop(columns="target"))
            live_x = scaler.transform(features.iloc[[-1]])
            y = training.target.to_numpy()
            classical = Ridge(alpha=1.0).fit(train_x, y)
            classic_prediction = float(classical.predict(live_x)[0])
            combined = classic_prediction
            quantum_prediction = None
            route = "classical_ridge"
            if self.config.quantum_enabled:
                from .quantum import feature_transform
                # Scaling is fitted only on mature training rows, not on the last row.
                bounded = np.pi * np.tanh(np.vstack((train_x, live_x)) / 3)
                features_q = feature_transform(bounded, method=self.config.quantum_feature_method,
                                               n_qubits=self.config.n_qubits, seed=self.config.seed)
                model_q = Ridge(alpha=1.0).fit(features_q[:-1], y)
                quantum_prediction = float(model_q.predict(features_q[[-1]])[0])
                combined = (1 - self.config.quantum_weight) * classic_prediction + self.config.quantum_weight * quantum_prediction
                route = "classical_ridge_plus_local_quantum_features"
            forecasts.append(combined)
            routes.append(route)
            details[str(symbol)] = {"classical_prediction": classic_prediction, "quantum_feature_prediction": quantum_prediction,
                                    "combined_return_prediction": combined, "training_samples": len(training),
                                    "last_training_feature_at": training.index[-1].isoformat(),
                                    "last_training_label_at": prices.index[-1].isoformat(),
                                    "prediction_horizon": "one next input period", "calibrated_probability": None}
        sample = returns.dropna().iloc[-self.config.training_window:].to_numpy()
        covariance = np.atleast_2d(np.cov(sample, rowvar=False))
        covariance = 0.95 * covariance + 0.05 * np.diag(np.diag(covariance))
        n = len(forecasts)
        allocation_details = None
        if self.config.allocation_control == "algorithm":
            from .adaptive_control import optimize_dynamic_allocation, check_dynamic_feasibility
            allocation_details = optimize_dynamic_allocation(
                forecasts, covariance, previous_weights=previous_weights,
                fee_bps=self.config.transaction_cost_bps, cash_rate=self.config.cash_rate,
                risk_aversion=self.config.risk_aversion)
            weights = np.asarray(allocation_details["weights"], dtype=float)
            cash_weight = float(allocation_details["cash_weight"])
            decision = check_dynamic_feasibility(weights, cash_weight, equity=equity,
                                                  data_age_seconds=data_age_seconds, owner_stop=manual_stop)
        else:
            cap = max(1 / n, 0.4)
            if self.config.allocation_method == "mean_variance":
                raw = mean_variance_weights(forecasts, covariance, risk_aversion=self.config.risk_aversion, bounds=(0, cap))
            else:
                raw = cvar_weights(sample, bounds=(0, cap))
            weights = raw * (1 - self.config.cash_buffer)
            cash_weight = 1 - float(weights.sum())
            decision = check_risk(weights, equity=equity, peak_equity=peak_equity,
                                  day_start_equity=day_start_equity, data_age_seconds=data_age_seconds,
                                  limits=self.limits, manual_kill=manual_stop)
        standard_deviations = np.sqrt(np.diag(covariance))
        denominator = np.outer(standard_deviations, standard_deviations)
        correlation = np.divide(covariance, denominator, out=np.zeros_like(covariance), where=denominator > 1e-16)
        np.fill_diagonal(correlation, 1.0)
        result = {"schema": "qunbit-extension/v1", "as_of": prices.index[-1].isoformat(),
                  "config": asdict(self.config), "assets": list(map(str, prices.columns)),
                  "forecasts": details, "proposed_weights": weights,
                  "proposed_cash_weight": cash_weight, "risk_decision": decision,
                  "allocation_control": self.config.allocation_control, "allocation_details": allocation_details,
                  "historical_portfolio_risk": historical_var_cvar(sample @ weights),
                  "exposure": exposure_report(weights, covariance=covariance),
                  "correlation_graph": contagion_graph(correlation),
                  "routes": routes, "physical_qpu": False, "execution_authorized": False,
                  "model_evaluation": "fitted_mature_historical_labels; no out-of-sample performance claim",
                  "original_qunbit_functions_loaded": original_features is not None,
                  "original_feature_sources": original_features["result"]["source_functions"] if original_features else [],
                  "original_feature_caps_applied": False, "profitability_proven": False}
        return json_safe(result)

