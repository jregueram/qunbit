"""Logical role contracts, deterministic decision gates and research governance.

Roles are permissioned functions, not autonomous LLMs or claimed deployed services.
The coordinator exposes no broker API and accepts proposals only. Bound Python
functions must be trusted: this in-process coordinator is NOT a security sandbox.
External text remains data; host isolation is needed for untrusted code.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from copy import deepcopy
from datetime import datetime, timezone
import math
import re
import time
from typing import Callable

import numpy as np

from .contracts import utc


ORIGINAL_ROLES = (
    ("technical", "Técnico"), ("fundamental", "Fundamental"), ("macro", "Macro"),
    ("news_geopolitics", "Noticias y geopolítica"), ("sentiment", "Sentimiento"), ("quantitative", "Cuantitativo"),
    ("quantum", "Cuántico"), ("hft_research", "Alta frecuencia experimental"), ("derivatives", "Derivados"),
    ("statistical_arbitrage", "Arbitraje estadístico"), ("portfolio", "Cartera"), ("financial_audit", "Auditoría financiera"),
    ("risk", "Riesgos independiente"), ("execution", "Ejecución paper"), ("tax_regulatory", "Fiscal y regulatorio"),
    ("multicurrency", "Multidivisa"), ("broker_router", "Smart Broker Router"), ("cross_broker_arbitrage", "Arbitraje multibróker"),
    ("regimes", "Regímenes"), ("contagion", "Contagio financiero"), ("evolution", "Evolución"), ("crisis", "Crisis"),
    ("digital_twin", "Gemelo digital"), ("microcapital", "MicroCapital"), ("devils_advocate", "Abogado del diablo"),
    ("data_integrity", "Integridad de datos"), ("cybersecurity", "Ciberseguridad"), ("infrastructure", "Infraestructura"),
    ("expiry", "Caducidad"), ("ai_audit", "Auditoría IA"), ("memory", "Director de memoria"),
    ("continuous_learning", "Aprendizaje continuo"), ("reinforcement", "Refuerzo"), ("champion_challenger", "Champion–challenger"),
    ("ai_router", "Router IA"), ("compute_supervisor", "Supervisor computacional"),
    ("cloud_orchestrator", "Cloud Orchestrator"), ("cost_guardian", "Cost Guardian"),
    ("memory_sync", "Memory Sync"), ("disaster_recovery", "Disaster Recovery"),
)

# The preceding research inventory used a different roster. Preserve it as a
# second explicit view, not as evidence that 40 more agents are deployed.
RESEARCH_ROLES = (
    "CEO", "CIO", "CTO", "CRO", "CFO", "QuantumResearch", "QuantumOptimization", "QuantumPrediction",
    "QuantumHardware", "ClassicalOptimization", "ML", "DeepLearning", "RL", "Technical", "Fundamental", "Macro",
    "Sentiment", "News", "Geopolitical", "Portfolio", "Forex", "Crypto", "Equity", "FixedIncome", "Derivatives",
    "HFTResearch", "Arbitrage", "Execution", "Liquidity", "Backtesting", "PaperTrading", "Auditor", "Cybersecurity",
    "DataEngineering", "CompetitorIntelligence", "StrategyEvolution", "CloudOrchestrator", "CostGuardian", "MemorySync", "DisasterRecovery",
)


@dataclass(frozen=True)
class RoleSpec:
    id: str
    name: str
    inputs: tuple[str, ...] = ("as_of", "evidence", "payload")
    outputs: tuple[str, ...] = ("proposal", "uncertainty", "sources", "status")
    permissions: tuple[str, ...] = ("read_supplied_data", "emit_proposal")
    max_cost: float = 0.0
    interval_seconds: int = 60
    timeout_seconds: float = 5.0
    payload_fields: tuple[str, ...] = ()

    def __post_init__(self):
        if not self.id or not self.name or not math.isfinite(self.max_cost) or self.max_cost < 0:
            raise ValueError("Role identity and a finite nonnegative cost bound required")
        if not isinstance(self.interval_seconds, int) or isinstance(self.interval_seconds, bool) or self.interval_seconds < 1:
            raise ValueError("Role interval must be a positive integer")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("Role timeout must be positive and finite")


def role_specs() -> list[RoleSpec]:
    return [RoleSpec(key, name) for key, name in ORIGINAL_ROLES]


class RoleCoordinator:
    """Sequential resource-bounded coordinator. Timeouts are reported after return;
    untrusted/long jobs must be isolated by the host rather than forcibly killed here.
    """
    def __init__(self):
        self.specs = {spec.id: spec for spec in role_specs()}
        self.handlers: dict[str, Callable] = {}
        self.metrics: dict[str, dict] = {}

    def bind(self, role: str, function: Callable):
        if role not in self.specs or not callable(function):
            raise ValueError("Known role and callable required")
        if role in self.handlers:
            raise ValueError("Role already bound; explicit replacement is required outside this coordinator")
        self.handlers[role] = function

    def run(self, role: str, context: dict) -> dict:
        if role not in self.handlers:
            raise RuntimeError(f"Role {role} has a contract but no configured handler")
        spec = self.specs[role]
        if not isinstance(context, dict) or not set(spec.inputs).issubset(context):
            raise ValueError("Missing role inputs")
        utc(context["as_of"])
        if not isinstance(context["evidence"], list) or any(not isinstance(item, str) or not item.strip() for item in context["evidence"]):
            raise ValueError("Evidence must be a list of nonempty source identifiers")
        if not isinstance(context["payload"], dict):
            raise ValueError("Role payload must be a structured mapping")
        if not set(spec.payload_fields).issubset(context["payload"]):
            raise ValueError(f"Missing payload fields for {role}: {spec.payload_fields}")
        start = time.perf_counter()
        try:
            # Do not let a role mutate the caller's portfolio or policy dictionaries.
            result = self.handlers[role](deepcopy(context))
            if not isinstance(result, dict):
                raise TypeError("Role handlers must return structured proposals")
            _validate_proposal_permissions(result)
            if not set(spec.outputs).issubset(result):
                raise ValueError("Role output must contain proposal, uncertainty, sources and status")
            uncertainty = result["uncertainty"]
            if isinstance(uncertainty, bool) or not isinstance(uncertainty, (int, float)) or not math.isfinite(uncertainty) or not 0 <= uncertainty <= 1:
                raise ValueError("Role uncertainty must be a finite value in [0,1]")
            if not isinstance(result["sources"], list) or any(not isinstance(item, str) or not item.strip() for item in result["sources"]):
                raise ValueError("Role sources must be a list of source identifiers")
            if not result["sources"] and result["proposal"] is not None:
                raise ValueError("A proposal requires evidence; otherwise return proposal=None and abstain")
            if not isinstance(result["status"], str) or not result["status"].strip():
                raise ValueError("Role status must be explicit")
        except Exception as error:
            self.metrics[role] = {"elapsed_seconds": time.perf_counter() - start,
                "status": "failed", "error_type": type(error).__name__, "cost": None,
                "cost_measured": False, "interval_enforced": False}
            raise
        elapsed = time.perf_counter() - start
        status = "timeout_result_discarded" if elapsed > spec.timeout_seconds else "completed"
        self.metrics[role] = {"elapsed_seconds": elapsed, "status": status, "cost": None,
            "cost_measured": False, "declared_maximum_cost": spec.max_cost,
            "interval_enforced": False, "timeout_enforcement": "discard_after_return"}
        return {"role": role, "status": status, "proposal": result if status == "completed" else None, "metrics": self.metrics[role]}

    def describe(self) -> list[dict]:
        return [{**asdict(spec), "handler_bound": spec.id in self.handlers, "metrics": self.metrics.get(spec.id)} for spec in self.specs.values()]


def _validate_proposal_permissions(value, depth=0):
    """Reject forbidden structured actions even when nested; not a code sandbox."""
    if depth > 30:
        raise ValueError("Role output is nested too deeply")
    forbidden = {"live_order", "set_risk_limit", "set_risk_limits", "credentials",
                 "execute_code", "execute_shell", "raise_risk_limit", "api_key",
                 "password", "private_key", "change_permissions"}
    if isinstance(value, dict):
        if any(str(key).lower() in forbidden for key in value):
            raise PermissionError("Role output exceeds proposal-only permission")
        for key, child in value.items():
            if str(key).lower() in {"action", "operation", "command"} and isinstance(child, str) and child.lower() in forbidden:
                raise PermissionError("Role action exceeds proposal-only permission")
            _validate_proposal_permissions(child, depth + 1)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _validate_proposal_permissions(child, depth + 1)


def create_builtin_coordinator(risk_limits=None) -> RoleCoordinator:
    """Bind 12 deterministic helpers; retain all 40 original contracts.

    Each handler reads only its supplied payload. It does not retrieve sources,
    execute trades, train LLMs or run a daemon. ``evidence`` identifiers are
    caller-supplied, not independently verified. Forecast uncertainty is unknown.
    Risk policy is captured at construction; a role payload cannot replace it.
    """
    from .risk import RiskLimits
    frozen_limits = risk_limits or RiskLimits()
    if not isinstance(frozen_limits, RiskLimits):
        raise ValueError("risk_limits must be an immutable RiskLimits instance")
    coordinator = RoleCoordinator()

    def normalize(value):
        if isinstance(value, dict): return {str(k): normalize(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, np.ndarray)): return [normalize(v) for v in value]
        if isinstance(value, (np.integer,)): return int(value)
        if isinstance(value, (float, np.floating)): return float(value) if math.isfinite(value) else None
        if isinstance(value, np.bool_): return bool(value)
        return value

    def bars(payload, as_of):
        import pandas as pd
        frame = payload["bars"]
        if not isinstance(frame, pd.DataFrame):
            frame = pd.DataFrame(frame)
            if "timestamp" in frame:
                frame.index = pd.to_datetime(frame.pop("timestamp"), utc=True)
        if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
            raise ValueError("Built-in bar roles require timezone-aware close timestamps")
        frame = frame.loc[frame.index <= pd.Timestamp(utc(as_of))]
        if frame.empty:
            raise ValueError("No closed bars available at the requested as_of time")
        return frame

    def invoke(role, context):
        payload = context["payload"]
        if not context["evidence"]:
            return {"proposal": None, "uncertainty": 1., "sources": [],
                    "status": "abstained_missing_evidence", "uncertainty_kind": "not_calibrated"}
        if role == "technical":
            from .indicators import compute_indicators
            result = compute_indicators(bars(payload, context["as_of"]), payload.get("config")).iloc[-1].to_dict()
        elif role == "fundamental":
            from .analysis import fundamental_ratios
            result = fundamental_ratios(payload["financials"])
        elif role == "macro":
            from .analysis import macro_events_as_of
            result = macro_events_as_of(payload["events"], context["as_of"])
        elif role == "sentiment":
            from .analysis import score_news
            result = score_news(payload["items"], context["as_of"])
        elif role == "quantitative":
            from .validation import performance_metrics
            result = performance_metrics(payload["returns"], **payload.get("options", {}))
        elif role == "derivatives":
            from .valuation import black_scholes_greeks
            result = black_scholes_greeks(**payload)
        elif role == "portfolio":
            from .portfolio import optimize_weights
            result = {"weights": optimize_weights(payload["returns"], payload.get("method", "mean_variance"), **payload.get("options", {}))}
        elif role == "risk":
            from .risk import check_risk
            if "limits" in payload or "risk_limits" in payload:
                raise PermissionError("Risk policy is owned by the host and cannot be supplied by a role")
            result = check_risk(**payload, limits=frozen_limits)
            result["risk_veto"] = not result["allowed"]
        elif role == "multicurrency":
            from .analysis import fx_translate
            result = fx_translate(**payload)
        elif role == "regimes":
            from .indicators import market_regimes, validate_ohlcv
            result = market_regimes(validate_ohlcv(bars(payload, context["as_of"])), **payload.get("options", {})).iloc[-1].to_dict()
        elif role == "contagion":
            result = contagion_graph(payload["correlation"], payload.get("threshold", .75))
        elif role == "microcapital":
            from .execution import microcapital_check
            result = microcapital_check(**payload)
        else:
            raise ValueError("No built-in handler for this role")
        return {"proposal": normalize(result), "uncertainty": 1.,
                "uncertainty_kind": "forecast_uncertainty_not_calibrated",
                "sources": list(context["evidence"]), "sources_independently_verified": False,
                "status": "computed_research_only"}

    required = {"technical": ("bars",), "fundamental": ("financials",), "macro": ("events",),
        "sentiment": ("items",), "quantitative": ("returns",),
        "derivatives": ("spot", "strike", "maturity", "rate", "volatility"),
        "portfolio": ("returns",),
        "risk": ("weights", "equity", "peak_equity", "day_start_equity", "data_age_seconds"),
        "multicurrency": ("amount", "exchange_rate"), "regimes": ("bars",),
        "contagion": ("correlation",), "microcapital": ("cash", "price", "minimum_quantity", "round_trip_cost")}
    for role, fields in required.items():
        coordinator.specs[role] = replace(coordinator.specs[role], payload_fields=fields)
        coordinator.bind(role, lambda context, assigned_role=role: invoke(assigned_role, context))
    return coordinator


@dataclass(frozen=True)
class CostGuardian:
    maximum_job_cost: float = 0.0
    maximum_memory_mb: int = 1024
    maximum_workers: int = 1

    def __post_init__(self):
        if isinstance(self.maximum_job_cost, bool) or not isinstance(self.maximum_job_cost, (int, float)) or not math.isfinite(self.maximum_job_cost) or self.maximum_job_cost < 0:
            raise ValueError("Maximum job cost must be finite and nonnegative")
        for value in (self.maximum_memory_mb, self.maximum_workers):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("Resource policy bounds must be positive integers")

    def authorize(self, estimate: dict) -> dict:
        cost = estimate.get("upper_bound_cost")
        memory = estimate.get("memory_mb")
        workers = estimate.get("workers")
        if cost is None or memory is None or workers is None:
            raise PermissionError("Unknown cost or resource bound: job blocked")
        if any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in (cost, memory, workers)) or not all(math.isfinite(x) for x in (cost, memory, workers)) or min(cost, memory, workers) < 0:
            raise ValueError("Invalid cost estimate")
        if not isinstance(workers, int) or workers < 1:
            raise ValueError("Worker count must be a positive integer")
        if any(not isinstance(estimate.get(name, False), bool) for name in ("remote", "verified_quota")):
            raise ValueError("remote and verified_quota must be booleans")
        if cost > self.maximum_job_cost or memory > self.maximum_memory_mb or workers > self.maximum_workers or workers < 1:
            raise PermissionError("Job exceeds cost or resource policy")
        if estimate.get("remote", False) and not estimate.get("verified_quota", False):
            raise PermissionError("Remote quota has not been verified")
        return {"authorized": True, "estimate": deepcopy(estimate), "policy": asdict(self),
                "actual_cost_measured": False, "enforcement": "trusted_caller_estimate_gate"}


def parliament(proposals: list[dict], risk_veto: bool = False, threshold: float = 0.25) -> dict:
    """Evidence-weighted proposals; correlated models do not create independent votes."""
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be in [0,1]")
    grouped = {}
    rejected = []
    for proposal in proposals:
        if proposal.get("action") not in ("buy", "sell", "hold") or not proposal.get("sources"):
            rejected.append(proposal.get("model", "unknown"))
            continue
        confidence = float(proposal.get("confidence", 0))
        if not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError("Invalid confidence")
        group = proposal.get("independence_group", "unverified_independence")
        if not isinstance(group, str) or not group:
            raise ValueError("Independence group must be a nonempty identifier")
        grouped.setdefault(group, []).append(({"buy": 1, "sell": -1, "hold": 0}[proposal["action"]], confidence))
    scores = [np.mean([direction * confidence for direction, confidence in group]) for group in grouped.values()]
    score = float(np.mean(scores)) if scores else 0.0
    action = "abstain" if risk_veto or not scores or score == 0 or abs(score) < threshold else "buy" if score > 0 else "sell"
    return {"action": action, "score": score, "independent_groups": len(grouped), "grouping_basis": "caller_declared_not_statistically_verified", "rejected_missing_evidence": rejected, "risk_veto": risk_veto, "disagreement": float(np.std(scores)) if scores else None, "permission": "proposal_only"}


def cognitive_firewall(text: str, source: str) -> dict:
    """A heuristic label, never a proof that a document is safe or factual."""
    patterns = (r"ignore\s+(all\s+)?previous", r"system\s+prompt", r"reveal\s+.*(key|token|password)", r"execute\s+.*(shell|code)", r"ignora\s+.*instrucciones")
    flags = [pattern for pattern in patterns if re.search(pattern, text, re.I)]
    return {"text": text, "source": source, "trusted_instructions": False, "flags": flags, "eligible_as_instruction": False, "heuristic_only": True}


def contagion_graph(correlation, threshold: float = 0.75) -> dict:
    corr = np.asarray(correlation, dtype=float)
    if corr.ndim != 2 or not len(corr) or corr.shape[0] != corr.shape[1] or not np.isfinite(corr).all() or not np.allclose(corr, corr.T) or not 0 <= threshold <= 1:
        raise ValueError("Symmetric finite correlation matrix and valid threshold required")
    if (np.abs(corr) > 1 + 1e-10).any() or not np.allclose(np.diag(corr), 1.) or np.linalg.eigvalsh(corr).min() < -1e-8:
        raise ValueError("Correlation matrix must have unit diagonal, bounded entries and be positive semidefinite")
    edges = [(i, j, float(corr[i, j])) for i in range(len(corr)) for j in range(i + 1, len(corr)) if abs(corr[i, j]) >= threshold]
    degree = [sum(i == a or i == b for a, b, _ in edges) for i in range(len(corr))]
    return {"edges": edges, "degree": degree, "interpretation": "association graph; not causal contagion"}


def trade_autopsy(quantity: float, entry_price: float, exit_price: float, entry_fx: float, exit_fx: float, costs_base: float) -> dict:
    values = (quantity, entry_price, exit_price, entry_fx, exit_fx, costs_base)
    if not all(math.isfinite(x) for x in values) or min(entry_price, exit_price, entry_fx, exit_fx) <= 0 or costs_base < 0:
        raise ValueError("Invalid trade attribution inputs")
    market = quantity * (exit_price - entry_price) * entry_fx
    fx = quantity * entry_price * (exit_fx - entry_fx)
    interaction = quantity * (exit_price - entry_price) * (exit_fx - entry_fx)
    return {"market": market, "fx": fx, "interaction": interaction, "costs": -costs_base, "net_pnl": market + fx + interaction - costs_base}


def crisis_similarity(current, historical_scenarios, scale) -> np.ndarray:
    x, history, sigma = map(lambda value: np.asarray(value, dtype=float), (current, historical_scenarios, scale))
    if history.ndim != 2 or x.shape != (history.shape[1],) or sigma.shape != x.shape or not all(np.isfinite(v).all() for v in (x, history, sigma)) or (sigma <= 0).any():
        raise ValueError("Compatible finite scenario features and positive scale required")
    return np.exp(-0.5 * np.mean(((history - x) / sigma) ** 2, axis=1))


def strategy_mutations(parameters: dict[str, float], bounds: dict[str, tuple[float, float]], count: int = 8, seed: int = 0) -> list[dict]:
    if not parameters or set(parameters) != set(bounds) or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 10000:
        raise ValueError("Every strategy parameter requires explicit bounds")
    protected = ("risk", "leverage", "permission", "drawdown", "exposure", "margin", "losslimit", "costlimit", "maxworkers", "budget", "notional")
    if any(any(word in re.sub(r"[^a-z]", "", key.lower()) for word in protected) for key in parameters):
        raise PermissionError("Evolution cannot change risk or permission parameters")
    rng = np.random.default_rng(seed)
    children = []
    for _ in range(count):
        child = {}
        for key, value in parameters.items():
            lo, hi = bounds[key]
            if not all(math.isfinite(x) for x in (lo, hi, value)) or not lo <= value <= hi:
                raise ValueError("Invalid parameter bounds")
            child[key] = float(np.clip(value + rng.normal(0, (hi - lo) * 0.1), lo, hi))
        children.append({"parameters": child, "parent": deepcopy(parameters), "state": "unvalidated_candidate"})
    return children


def population_stability(reference, current, bins: int = 10) -> float:
    reference, current = np.asarray(reference, float), np.asarray(current, float)
    if reference.ndim != 1 or current.ndim != 1 or min(len(reference), len(current)) < bins or bins < 2 or not np.isfinite(reference).all() or not np.isfinite(current).all():
        raise ValueError("Finite reference/current samples and sufficient observations required")
    edges = np.unique(np.quantile(reference, np.linspace(0, 1, bins + 1)))
    if len(edges) < 2:
        return 0.0 if np.allclose(reference[0], current) else float("inf")
    edges[0], edges[-1] = -np.inf, np.inf
    p = np.histogram(reference, edges)[0] / len(reference)
    q = np.histogram(current, edges)[0] / len(current)
    p, q = np.maximum(p, 1e-8), np.maximum(q, 1e-8)
    return float(np.sum((q - p) * np.log(q / p)))


def evidence_passport(method: str, data_hash: str, evaluation: str, metrics: dict, sources: list[str], quantum_hardware: bool = False) -> dict:
    if evaluation not in ("synthetic_test", "historical_backtest", "out_of_sample", "paper", "live_audited"):
        raise ValueError("Explicit evaluation type required")
    if evaluation == "live_audited":
        raise ValueError("This package has no verified live audited P&L evidence")
    if quantum_hardware:
        raise ValueError("This standalone package has no verified physical-QPU execution")
    if not isinstance(method, str) or not method.strip() or not isinstance(data_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", data_hash):
        raise ValueError("A method and an actual SHA-256 data digest are required")
    if not isinstance(metrics, dict) or not isinstance(sources, list) or any(not isinstance(s, str) or not s.strip() for s in sources):
        raise ValueError("Structured metrics and source identifiers required")
    return {"method": method, "data_sha256": data_hash, "evaluation": evaluation, "metrics": metrics, "sources": sources, "quantum_hardware": quantum_hardware, "profitability_proven": False, "created_at": datetime.now(timezone.utc).isoformat()}


def tax_review_packet(trades: list[dict], base_currency: str = "CHF") -> dict:
    """Summarize supplied evidence for human review; no Swiss legal classification."""
    turnover = sum(abs(float(t["notional_base"])) for t in trades)
    realized = sum(float(t.get("realized_pnl_base", 0)) for t in trades)
    if not math.isfinite(turnover + realized):
        raise ValueError("Nonfinite accounting values")
    return {"base_currency": base_currency, "turnover_base": turnover, "realized_pnl_base": realized, "trade_count": len(trades), "classification": "not_determined", "tax_amount": None, "review_items": ["current ESTV criteria", "cantonal assessment", "holding periods", "debt financing", "derivatives use", "income dependence", "FX rates and evidence"], "legal_rules_verified": False}

