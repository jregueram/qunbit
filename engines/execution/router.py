"""Compare dated paper quotes for one exact instrument, without execution authority."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING


@dataclass(frozen=True)
class Contract:
    underlying: str
    venue: str
    kind: str = "cash"
    currency: str = "CHF"
    expiry: str = ""
    multiplier: int = 1
    settlement: str = "cash"
    strike: str = ""
    right: str = ""

    def __post_init__(self):
        if (
            not self.underlying
            or not self.venue
            or self.currency not in {"CHF", "USD", "EUR"}
        ):
            raise ValueError("invalid contract identity")
        if type(self.multiplier) is not int or self.multiplier <= 0:
            raise ValueError("invalid contract multiplier")
        if self.kind not in {"cash", "future", "option", "cfd"}:
            raise ValueError("unsupported contract")
        if self.kind in {"future", "option"} and not self.expiry:
            raise ValueError("derivative needs an expiry")
        if self.kind == "option" and (
            not self.strike or self.right not in {"call", "put"}
        ):
            raise ValueError("option needs strike and right")


@dataclass(frozen=True)
class Offer:
    broker: str
    contract: Contract
    at: datetime
    bid_cents: int
    ask_cents: int
    depth: int
    lot_size: int = 1
    commission_chf_cents: int = 0
    slippage_bps: int = 0
    fx_chf: Decimal = Decimal("1")
    fx_fee_bps: int = 0
    latency_ms: int = 0
    probability_bps: int = 10000
    collateral_bps: int = 10000
    available_chf_cents: int = 0
    owned_quantity: int = 0
    counterparty_eligible: bool = True

    def __post_init__(self):
        whole = (
            self.depth,
            self.commission_chf_cents,
            self.slippage_bps,
            self.fx_fee_bps,
            self.latency_ms,
            self.probability_bps,
            self.collateral_bps,
            self.available_chf_cents,
            self.owned_quantity,
        )
        if (
            not self.broker
            or self.at.utcoffset() is None
            or any(type(i) is not int or i < 0 for i in whole)
        ):
            raise ValueError("invalid venue observation")
        if any(
            type(i) is not int or i < 1
            for i in (self.bid_cents, self.ask_cents, self.lot_size)
        ):
            raise ValueError("invalid book or lot")
        if (
            self.bid_cents > self.ask_cents
            or max(self.slippage_bps, self.fx_fee_bps, self.probability_bps) > 10000
        ):
            raise ValueError("invalid book or rates")
        if (
            not isinstance(self.fx_chf, Decimal)
            or not self.fx_chf.is_finite()
            or self.fx_chf <= 0
        ):
            raise ValueError("invalid exchange rate")
        if self.contract.currency == "CHF" and self.fx_chf != 1:
            raise ValueError("CHF conversion must equal one")
        if self.contract.kind == "cash" and self.collateral_bps < 10000:
            raise ValueError("full cash funding required")


def _ceil(value):
    return int(Decimal(value).to_integral_value(rounding=ROUND_CEILING))


def _compare(
    offer,
    contract,
    side,
    quantity,
    now,
    max_age_ms,
    max_latency_ms,
    min_probability_bps,
):
    if offer.contract != contract:
        return "different_contract"
    age = (now - offer.at).total_seconds() * 1000
    if not 0 <= age <= max_age_ms:
        return "quote_outside_time_window"
    if not offer.counterparty_eligible:
        return "counterparty_limit"
    if offer.latency_ms > max_latency_ms or offer.probability_bps < min_probability_bps:
        return "execution_quality"
    if quantity % offer.lot_size or quantity > offer.depth:
        return "insufficient_size_or_depth"
    if side == "sell" and quantity > offer.owned_quantity:
        return "position_not_held_at_venue"
    touch = offer.ask_cents if side == "buy" else offer.bid_cents
    gross = touch * quantity * contract.multiplier * offer.fx_chf
    friction = (
        _ceil(gross * (offer.slippage_bps + offer.fx_fee_bps) / 10000)
        + offer.commission_chf_cents
    )
    if (
        side == "buy"
        and _ceil(gross * offer.collateral_bps / 10000) + friction
        > offer.available_chf_cents
    ):
        return "insufficient_collateral"
    # Rank by the net cash debited, or the negative of net proceeds credited.
    signed_cost = _ceil(gross if side == "buy" else -gross) + friction
    return {
        "broker": offer.broker,
        "touch_cents": touch,
        "currency": contract.currency,
        "signed_cost_chf_cents": signed_cost,
        "modeled_fee_slippage_fx_chf_cents": friction,
        "age_ms": round(age, 3),
        "latency_ms": offer.latency_ms,
        "fill_probability_bps": offer.probability_bps,
    }


def rank(
    contract,
    offers,
    *,
    side,
    quantity,
    at,
    max_age_ms=1000,
    max_latency_ms=500,
    min_probability_bps=9500,
):
    if (
        side not in ("buy", "sell")
        or type(quantity) is not int
        or quantity < 1
        or at.utcoffset() is None
    ):
        raise ValueError("invalid route request")
    if (
        any(
            type(v) is not int or v < 0
            for v in (max_age_ms, max_latency_ms, min_probability_bps)
        )
        or min_probability_bps > 10000
    ):
        raise ValueError("invalid routing constraints")
    ranked, rejects = [], {}
    seen = set()
    for offer in offers:
        if offer.broker in seen:
            raise ValueError(
                "duplicate observation for broker; pass one current snapshot"
            )
        seen.add(offer.broker)
        result = _compare(
            offer,
            contract,
            side,
            quantity,
            at,
            max_age_ms,
            max_latency_ms,
            min_probability_bps,
        )
        if isinstance(result, str):
            rejects[offer.broker] = result
        else:
            ranked.append(result)
    ranked.sort(
        key=lambda r: (
            r["signed_cost_chf_cents"],
            -r["fill_probability_bps"],
            r["latency_ms"],
            r["broker"],
        )
    )
    return {
        "mode": "shadow",
        "chosen": ranked[0]["broker"] if ranked else None,
        "eligible": ranked,
        "rejected": rejects,
    }
