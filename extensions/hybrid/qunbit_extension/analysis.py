"""Deterministic fundamentals, macro/news factors and a restricted JSON DSL.

Outputs are transparent calculations, not investment recommendations. News
confidence measures lexicon coverage, not source truth or a calibrated forecast.
The strategy language contains data only: no eval, Python, imports or functions.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import math
import re
from typing import Any
import numpy as np
import pandas as pd


def _finite(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _timestamp(value):
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp):
        raise ValueError("a timestamp is required")
    if timestamp.tzinfo is None:
        raise ValueError("timestamps must include timezone information")
    return timestamp.tz_convert("UTC")


def fundamental_ratios(financials: Mapping[str, float | None]) -> dict[str, float | None]:
    """Use same-currency, same-period financial inputs; missing ratios are None.

    Accepted fields: revenue, net_income, operating_income, ebitda,
    free_cash_flow, total_assets, total_equity, total_debt, cash,
    current_assets, current_liabilities, market_cap, price, shares_outstanding.
    No data are downloaded and accounting dates are not inferred.
    """
    allowed = {"revenue", "net_income", "operating_income", "ebitda", "free_cash_flow",
               "total_assets", "total_equity", "total_debt", "cash", "current_assets",
               "current_liabilities", "market_cap", "price", "shares_outstanding"}
    if set(financials) - allowed:
        raise ValueError(f"unsupported financial fields: {sorted(set(financials)-allowed)}")
    numbers = {key: None if value is None else _finite(value, key)
               for key, value in financials.items()}
    for key in ("total_assets", "total_debt", "cash", "current_assets", "current_liabilities",
                "market_cap", "price", "shares_outstanding"):
        if numbers.get(key) is not None and numbers[key] < 0:
            raise ValueError(f"{key} cannot be negative")
    cap = numbers.get("market_cap")
    if cap is None and numbers.get("price") is not None and numbers.get("shares_outstanding") is not None:
        cap = numbers["price"] * numbers["shares_outstanding"]
    debt, cash = numbers.get("total_debt"), numbers.get("cash")
    enterprise = None if cap is None or debt is None or cash is None else cap + debt - cash

    def ratio(top, bottom, positive_denominator=False):
        if top is None or bottom is None or bottom == 0 or (positive_denominator and bottom <= 0):
            return None
        return top / bottom

    get = numbers.get
    return {
        "market_cap": cap, "enterprise_value": enterprise,
        "net_debt": None if debt is None or cash is None else debt - cash,
        "net_margin": ratio(get("net_income"), get("revenue"), True),
        "operating_margin": ratio(get("operating_income"), get("revenue"), True),
        "return_on_assets": ratio(get("net_income"), get("total_assets"), True),
        "return_on_equity": ratio(get("net_income"), get("total_equity"), True),
        "debt_to_equity": ratio(debt, get("total_equity"), True),
        "current_ratio": ratio(get("current_assets"), get("current_liabilities"), True),
        "price_to_earnings": ratio(cap, get("net_income"), True),
        "price_to_sales": ratio(cap, get("revenue"), True),
        "price_to_book": ratio(cap, get("total_equity"), True),
        "enterprise_value_to_ebitda": ratio(enterprise, get("ebitda"), True),
        "free_cash_flow_yield": ratio(get("free_cash_flow"), cap, True),
    }


def discounted_cash_flow(projected_cash_flows: Sequence[float], discount_rate: float,
                          terminal_growth: float, net_debt: float = 0.0,
                          shares_outstanding: float | None = None) -> dict:
    """Annual end-of-period FCFF DCF with Gordon-growth terminal value.

    Caller supplies forecasts and WACC. Cash flows are unlevered firm cash flows;
    using equity cash flows here would double-count the debt adjustment.
    """
    flows = [_finite(value, "cash_flow") for value in projected_cash_flows]
    if not 1 <= len(flows) <= 100:
        raise ValueError("provide between one and 100 annual cash-flow forecasts")
    rate = _finite(discount_rate, "discount_rate")
    growth = _finite(terminal_growth, "terminal_growth")
    debt = _finite(net_debt, "net_debt")
    if rate <= growth or rate <= -1 or growth <= -1:
        raise ValueError("discount_rate must exceed terminal_growth, and both must exceed -1")
    if flows[-1] < 0:
        raise ValueError("Gordon-growth terminal value requires a nonnegative terminal cash flow")
    present_values = [value / (1 + rate) ** year for year, value in enumerate(flows, start=1)]
    terminal = flows[-1] * (1 + growth) / (rate - growth)
    terminal_pv = terminal / (1 + rate) ** len(flows)
    enterprise = sum(present_values) + terminal_pv
    equity = enterprise - debt
    share_value = None
    if shares_outstanding is not None:
        shares = _finite(shares_outstanding, "shares_outstanding")
        if shares <= 0:
            raise ValueError("shares_outstanding must be positive")
        share_value = equity / shares
    return {"enterprise_value": enterprise, "equity_value": equity,
            "value_per_share": share_value, "present_cash_flows": present_values,
            "terminal_value": terminal, "present_terminal_value": terminal_pv,
            "terminal_value_fraction": None if enterprise == 0 else terminal_pv / enterprise,
            "discount_rate": rate, "terminal_growth": growth,
            "model": "annual_fcff_end_of_period_gordon_growth",
            "status": "scenario_calculation_not_verified_fair_value"}


dcf = discounted_cash_flow


def real_return(nominal_return: float, inflation_rate: float) -> float:
    nominal, inflation = _finite(nominal_return, "nominal_return"), _finite(inflation_rate, "inflation_rate")
    if nominal < -1 or inflation <= -1:
        raise ValueError("nominal return must be >= -1 and inflation must be > -1")
    return (1 + nominal) / (1 + inflation) - 1


def macro_surprise(actual: float, consensus: float, historical_std: float | None = None) -> dict:
    actual, consensus = _finite(actual, "actual"), _finite(consensus, "consensus")
    standardized = None
    if historical_std is not None:
        std = _finite(historical_std, "historical_std")
        if std <= 0:
            raise ValueError("historical_std must be positive and estimated from prior releases")
        standardized = (actual - consensus) / std
    return {"actual": actual, "consensus": consensus, "surprise": actual - consensus,
            "standardized_surprise": standardized}


def macro_events_as_of(events: Sequence[Mapping], as_of) -> list[dict]:
    """Filter by both official release and receipt time; avoid revision look-ahead."""
    cutoff = _timestamp(as_of)
    results = []
    for event in events:
        release, receipt = _timestamp(event["released_at"]), _timestamp(event["received_at"])
        if receipt < release:
            raise ValueError("macro received_at cannot precede released_at")
        if release > cutoff or receipt > cutoff:
            continue
        source = str(event.get("source", "")).strip()
        if not source:
            raise ValueError("macro observations require a source")
        result = macro_surprise(event["actual"], event["consensus"], event.get("historical_std"))
        result.update(name=str(event.get("name", "unknown")), source=source,
                      source_url=event.get("source_url"), released_at=release.isoformat(),
                      received_at=receipt.isoformat(), vintage=event.get("vintage"))
        results.append(result)
    return sorted(results, key=lambda x: x["received_at"])


def fx_translate(amount: float, exchange_rate: float, source_currency: str = "",
                  target_currency: str = "") -> dict:
    """exchange_rate is TARGET currency units per one SOURCE currency unit."""
    amount, rate = _finite(amount, "amount"), _finite(exchange_rate, "exchange_rate")
    if rate <= 0:
        raise ValueError("exchange_rate must be positive")
    return {"source_amount": amount, "translated_amount": amount * rate,
            "exchange_rate": rate, "source_currency": source_currency,
            "target_currency": target_currency, "rate_convention": "target_per_source"}


DEFAULT_NEWS_LEXICON = {
    "growth": 1., "profit": 1., "profits": 1., "upgrade": 1.5, "beats": 1.,
    "recovery": 1., "expansion": 1., "dividend": .5, "record": .5,
    "loss": -1., "losses": -1., "downgrade": -1.5, "misses": -1.,
    "fraud": -2., "bankruptcy": -2., "default": -1.5, "recession": -1.,
    "crecimiento": 1., "beneficio": 1., "beneficios": 1., "mejora": 1.,
    "recuperación": 1., "expansión": 1., "dividendo": .5,
    "pérdida": -1., "pérdidas": -1., "fraude": -2., "quiebra": -2.,
    "impago": -1.5, "recesión": -1., "recorte": -1.,
}
NEGATIONS = {"not", "no", "never", "without", "sin", "nunca"}


@dataclass(frozen=True)
class NewsItem:
    title: str
    text: str
    published_at: str
    received_at: str
    source: str
    source_url: str = ""
    identifier: str = ""


def score_news(items: Sequence[NewsItem | Mapping], as_of, lexicon: Mapping[str, float] | None = None,
                half_life_hours: float = 24.0) -> dict:
    """English/Spanish lexicon baseline with auditable per-item provenance.

    This does not resolve entity relevance, sarcasm, credibility, facts or
    investment impact. Feed only news whose subject you have already identified.
    No web retrieval or external language model is implied.
    """
    cutoff = _timestamp(as_of)
    half_life = _finite(half_life_hours, "half_life_hours")
    if half_life <= 0:
        raise ValueError("half_life_hours must be positive")
    words = {str(k).lower(): _finite(v, "lexicon_weight")
             for k, v in (DEFAULT_NEWS_LEXICON if lexicon is None else lexicon).items()}
    rows, seen = [], set()
    for raw in items:
        item = raw if isinstance(raw, NewsItem) else NewsItem(**raw)
        published, received = _timestamp(item.published_at), _timestamp(item.received_at)
        if received < published:
            raise ValueError("news received_at cannot precede published_at")
        if published > cutoff or received > cutoff:
            continue
        if not item.source.strip():
            raise ValueError("news source is required for provenance")
        identity = item.identifier or item.source_url or (item.title, item.published_at, item.source)
        if identity in seen:
            continue
        seen.add(identity)
        tokens = re.findall(r"[^\W\d_]+", (item.title + " " + item.text).lower(), flags=re.UNICODE)
        hits = []
        for i, token in enumerate(tokens):
            if token in words:
                weight = words[token]
                if any(word in NEGATIONS for word in tokens[max(0, i-3):i]):
                    weight = -weight
                hits.append({"token": token, "weight": weight})
        magnitude = sum(abs(x["weight"]) for x in hits)
        score = 0.0 if magnitude == 0 else sum(x["weight"] for x in hits) / magnitude
        coverage = len(hits) / max(len(tokens), 1)
        # A low cap makes the deliberately limited method visible in downstream use.
        confidence = min(.6, coverage * 3)
        age_hours = (cutoff - published).total_seconds() / 3600
        weight = 2 ** (-age_hours / half_life) * confidence
        rows.append({"title": item.title, "source": item.source, "source_url": item.source_url,
                     "identifier": item.identifier, "published_at": published.isoformat(),
                     "received_at": received.isoformat(), "score": score,
                     "confidence": confidence, "confidence_kind": "heuristic_lexicon_coverage",
                     "age_hours": age_hours, "aggregation_weight": weight, "matches": hits})
    weight_sum = sum(row["aggregation_weight"] for row in rows)
    return {"as_of": cutoff.isoformat(), "method": "lexicon_baseline_v1",
            "score": None if weight_sum == 0 else sum(row["score"] * row["aggregation_weight"] for row in rows) / weight_sum,
            "items": rows, "eligible_items": len(rows),
            "limitations": ["not a factual verification", "not entity-aware",
                            "not a calibrated return forecast", "limited negation handling"]}


@dataclass(frozen=True)
class StrategySpec:
    name: str
    buy: dict | None = None
    sell: dict | None = None
    parameters: dict = field(default_factory=dict)
    description: str = ""

    def to_dict(self):
        return {"name": self.name, "buy": self.buy, "sell": self.sell,
                "parameters": self.parameters, "description": self.description}


_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
_OPERATORS = {">", ">=", "<", "<=", "==", "!=", "cross_above", "cross_below"}


def _validate_field(value):
    if not isinstance(value, str) or not _FIELD.fullmatch(value) or "__" in value:
        raise ValueError("field names must be plain identifiers without attribute access")


def _scalar(value):
    return value is None or isinstance(value, (str, bool, int, float)) and (
        not isinstance(value, (int, float)) or isinstance(value, bool) or math.isfinite(value))


def _validate_rule(rule, depth=0, counter=None):
    counter = [0] if counter is None else counter
    counter[0] += 1
    if depth > 8 or counter[0] > 128:
        raise ValueError("strategy expression exceeds the depth/size limit")
    if not isinstance(rule, dict) or not rule:
        raise ValueError("each rule must be a nonempty object")
    logical = set(rule) & {"all", "any", "not"}
    if logical:
        if len(rule) != 1:
            raise ValueError("logical rules must have exactly one operator")
        op = next(iter(logical))
        children = [rule[op]] if op == "not" else rule[op]
        if not isinstance(children, list) or not 1 <= len(children) <= 32:
            raise ValueError("all/any require one to 32 child rules")
        for child in children:
            _validate_rule(child, depth+1, counter)
        return
    if set(rule) - {"field", "op", "value", "field2"} or "field" not in rule or "op" not in rule:
        raise ValueError("comparison must contain field, op, and exactly one of value/field2")
    if ("value" in rule) == ("field2" in rule):
        raise ValueError("choose exactly one of value and field2")
    _validate_field(rule["field"])
    if rule["op"] not in _OPERATORS:
        raise ValueError(f"unsupported operator: {rule['op']!r}")
    if "field2" in rule:
        _validate_field(rule["field2"])
    elif not _scalar(rule["value"]) or rule["value"] is None:
        raise ValueError("comparison values must be finite JSON scalars")


def parse_strategy_dsl(spec: str | Mapping | StrategySpec) -> StrategySpec:
    """Parse a data-only JSON strategy; natural-language/code inputs are rejected.

    Example: {"name":"rsi","buy":{"field":"rsi","op":"<","value":30},
              "sell":{"field":"rsi","op":">","value":70}}
    Expressions support all/any/not and scalar or field-to-field comparisons.
    """
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key {key!r}")
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError(f"nonfinite JSON value {value!r} is forbidden")
    if isinstance(spec, StrategySpec):
        spec = spec.to_dict()
    if isinstance(spec, str):
        if len(spec) > 32768:
            raise ValueError("strategy JSON exceeds 32768 characters")
        try:
            spec = json.loads(spec, object_pairs_hook=unique_keys, parse_constant=reject_constant)
        except (json.JSONDecodeError, RecursionError) as error:
            raise ValueError("only the documented JSON strategy DSL is accepted; no executable code") from error
    if not isinstance(spec, Mapping):
        raise ValueError("strategy must be a JSON object")
    if set(spec) - {"name", "buy", "sell", "parameters", "description"}:
        raise ValueError("unknown strategy keys; executable code and imports are not supported")
    name = spec.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError("strategy requires a name of one to 100 characters")
    if spec.get("buy") is None and spec.get("sell") is None:
        raise ValueError("strategy requires at least one buy or sell rule")
    for side in ("buy", "sell"):
        if spec.get(side) is not None:
            _validate_rule(spec[side])
    parameters = spec.get("parameters", {})
    if not isinstance(parameters, dict) or len(parameters) > 32:
        raise ValueError("parameters must be an object with at most 32 scalar fields")
    for key, value in parameters.items():
        _validate_field(key)
        if not _scalar(value):
            raise ValueError("parameters may contain only finite JSON scalars")
    description = spec.get("description", "")
    if not isinstance(description, str) or len(description) > 2000:
        raise ValueError("description must be text of at most 2000 characters")
    # A JSON roundtrip copies nested inputs so callers cannot mutate validated ASTs accidentally.
    clean = json.loads(json.dumps(dict(spec), allow_nan=False))
    return StrategySpec(name.strip(), clean.get("buy"), clean.get("sell"),
                         clean.get("parameters", {}), description)


def evaluate_strategy_dsl(spec: StrategySpec | Mapping | str,
                           features: Mapping | pd.DataFrame) -> dict:
    """Evaluate only supplied observations. Crossings need two rows of history.

    Missing/warm-up values use three-valued logic; NOT(missing) cannot trigger a
    trade. Conflicting buy and sell clauses resolve to hold with conflict=True.
    """
    spec = parse_strategy_dsl(spec)
    if isinstance(features, pd.DataFrame):
        if not features.index.is_monotonic_increasing or not features.index.is_unique:
            raise ValueError("feature history must be uniquely ordered")
        if features.columns.duplicated().any():
            raise ValueError("feature column names must be unique")
    elif not isinstance(features, Mapping):
        raise ValueError("features must be a mapping or DataFrame")
    missing = set()

    def value(name, previous=False):
        if name not in features:
            missing.add(name)
            return None
        if isinstance(features, pd.DataFrame):
            offset = 2 if previous else 1
            if len(features) < offset:
                missing.add(f"{name}:previous")
                return None
            result = features[name].iloc[-offset]
        else:
            if previous:
                missing.add(f"{name}:previous")
                return None
            result = features[name]
        if result is None or not np.isscalar(result) or pd.isna(result):
            missing.add(name)
            return None
        if isinstance(result, (float, np.floating)) and not math.isfinite(result):
            missing.add(name)
            return None
        return result

    def evaluate(rule):
        if rule is None:
            return False
        if "not" in rule:
            answer = evaluate(rule["not"])
            return None if answer is None else not answer
        for op in ("all", "any"):
            if op in rule:
                answers = [evaluate(child) for child in rule[op]]
                if op == "all":
                    return False if False in answers else None if None in answers else True
                return True if True in answers else None if None in answers else False
        a = value(rule["field"])
        b = value(rule["field2"]) if "field2" in rule else rule["value"]
        if a is None or b is None:
            return None
        op = rule["op"]
        try:
            if op in {"cross_above", "cross_below"}:
                previous_a = value(rule["field"], True)
                previous_b = value(rule["field2"], True) if "field2" in rule else b
                if previous_a is None or previous_b is None:
                    return None
                return bool(previous_a <= previous_b and a > b) if op == "cross_above" else bool(previous_a >= previous_b and a < b)
            if op == ">": return bool(a > b)
            if op == ">=": return bool(a >= b)
            if op == "<": return bool(a < b)
            if op == "<=": return bool(a <= b)
            if op == "==": return bool(a == b)
            if op == "!=": return bool(a != b)
        except (TypeError, ValueError):
            missing.add(f"{rule['field']}:type_mismatch")
            return None
        raise ValueError("unreachable unsupported operation")

    buy, sell = evaluate(spec.buy), evaluate(spec.sell)
    conflict = buy is True and sell is True
    action = "hold" if conflict else "buy" if buy is True else "sell" if sell is True else "hold"
    return {"name": spec.name, "action": action, "buy": buy is True, "sell": sell is True,
            "ready": buy is not None and sell is not None, "conflict": conflict,
            "missing_fields": sorted(missing), "status": "research_signal_only"}
