"""Executable spot amounts and paper costs, shared by the screen and ledger."""

from dataclasses import dataclass
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from paper_trading.v2_market import SCALE

MIN_TARGET_CENTS = 2_000
MIN_GROSS_CENTS = 100
SLIPPAGE = D("0.0005")
FEE = D("0.001")
MIN_FEE_CENTS = 5


def cents(amount, rounding=ROUND_HALF_UP):
    return int((D(amount) * 100).to_integral_value(rounding=rounding))


def value(units, price):
    return cents(D(units) * price / SCALE)


def paper_fee(gross_cents, legs):
    per_leg = (D(gross_cents) * FEE).to_integral_value(rounding=ROUND_CEILING)
    return legs * max(MIN_FEE_CENTS, int(per_leg))


def purchase_budget(target_gap, cash, legs):
    budget = max(0, min(target_gap, cash))
    if budget + paper_fee(budget, legs) <= cash:
        return budget
    # Each leg rounds up to a cent. The continuous bound is at most two cents
    # above the affordable gross for a two-leg order.
    budget = min(budget, int(D(cash) / (1 + legs * FEE)), cash - legs * MIN_FEE_CENTS)
    while budget > 0 and budget + paper_fee(budget, legs) > cash:
        budget -= 1
    return max(0, budget)


def amount(book, side, qty, *, legs=1, settled_chf=None):
    if legs not in (1, 2):
        raise ValueError("Número de tramos de ejecución no válido")
    price = book.ask * (1 + SLIPPAGE) ** legs if side == "buy" else book.bid * (1 - SLIPPAGE) ** legs
    notional = D(qty) * price / SCALE if settled_chf is None else settled_chf
    if settled_chf is not None:
        price = settled_chf * SCALE / qty
    gross = cents(notional, ROUND_CEILING if side == "buy" else ROUND_FLOOR)
    return price, gross, paper_fee(gross, legs)


@dataclass(frozen=True)
class Plan:
    qty: int
    price: D
    gross: int
    fee: int
    reason: str | None


def size_order(book, side, target_fraction, *, cash, equity, held, quantity_step=None, legs=1,
               require_exit_depth=False, autonomous=False, fx_market=None):
    fraction = D(str(target_fraction))
    if not fraction.is_finite() or not 0 <= fraction <= 1:
        raise ValueError("La fracción de patrimonio debe estar entre cero y uno")
    target = D(equity) * fraction
    minimum = 1 if autonomous else MIN_GROSS_CENTS
    reason = None
    if side == "buy":
        gap = int(target) - value(held, book.mid)
        if gap < (1 if autonomous else MIN_TARGET_CENTS):
            reason = "at_target"
        budget = purchase_budget(gap, cash, legs)
        qty = int(D(budget) * SCALE / (100 * book.ask * (1 + SLIPPAGE) ** legs))
        qty = min(qty, int(book.ask_size * SCALE))
        if autonomous and fx_market and fx_market.get("fx_depth"):
            # Buy whole lots of the quote currency, as the settlement path does.
            # An indicative cross rate alone can overdraw cash by one FX lot.
            rules = fx_market.get("fx_rules") or {}
            fx_step = D(str(rules.get("quantity_step") or 0))
            if fx_step.is_finite() and fx_step > 0:
                fx_ask = D(fx_market["fx_depth"]["ask"])
                native_ask = D(fx_market["native_depth"]["ask"])
                fx_capacity = min(D(budget) / (100 * fx_ask * (1 + SLIPPAGE)),
                                  D(fx_market["fx_depth"]["ask_size"]))
                fx_units = (fx_capacity / fx_step).to_integral_value(rounding=ROUND_FLOOR) * fx_step
                qty = min(qty, int(fx_units * SCALE / (native_ask * (1 + SLIPPAGE))))
        if require_exit_depth:
            exit_room = max(0, int(book.bid_size * SCALE) - held)
            if qty > exit_room and value(exit_room, book.bid) < minimum:
                reason = reason or "exit_depth"
            qty = min(qty, exit_room)
    elif side == "sell":
        if held == 0:
            reason = "flat"
        reduction = int(target * SCALE / (100 * book.mid))
        if fraction == 1 or value(max(0, held - reduction), book.mid) < minimum:
            reduction = held
        qty = min(held, int(book.bid_size * SCALE), reduction)
    else:
        raise ValueError("Lado de orden desconocido")
    if quantity_step is not None:
        step=D(str(quantity_step))*SCALE
        if not step.is_finite() or step<1 or step!=step.to_integral_value():
            raise ValueError("Lote incompatible con la precisión de cartera")
        qty=qty//int(step)*int(step)
    price, gross, fee = amount(book, side, qty, legs=legs)
    if qty <= 0 or gross < minimum or (autonomous and side == "sell" and gross <= fee):
        reason = reason or "below_lot"
    if side == "buy" and gross + fee > cash:
        reason = reason or "insufficient_cash"
    return Plan(qty, price, gross, fee, reason)


def reserved_fee_cents(gross_cents, rates_bps):
    """Conservative CHF fee scenario, including the first leg's charge in the second."""
    accrued = 0
    for bps in rates_bps:
        rate = max(FEE, D(str(bps)) / 10000)
        charge = (D(gross_cents + accrued) * rate).to_integral_value(rounding=ROUND_CEILING)
        accrued += max(MIN_FEE_CENTS, int(charge))
    return accrued


def round_trip_cost(book, side, plan, *, legs=1, cost_reserve=None):
    buy = side == "buy"
    _, other_gross, other_fee = amount(book, "sell" if buy else "buy", plan.qty, legs=legs)
    buy_gross, sell_gross = (
        (plan.gross, other_gross) if buy else (other_gross, plan.gross)
    )
    mid_notional = D(plan.qty) * book.mid / SCALE
    actual = D(buy_gross - sell_gross + plan.fee + other_fee) / (100 * mid_notional)
    baseline = (
        (book.ask - book.bid) / book.mid
        + 2 * legs * SLIPPAGE
        + legs * max(2 * FEE, D(2 * MIN_FEE_CENTS) / (100 * mid_notional))
    )
    if buy and cost_reserve:
        if len(cost_reserve) != legs:
            raise ValueError("La reserva debe identificar cada tramo de la compra")
        # Each side retains its actual paper gross, spread and rounded minimum.
        # Reserve venue rates on top of slippage, without debiting the wallet.
        rates = [bps for bps, _ in cost_reserve]
        fees = reserved_fee_cents(buy_gross, rates) + reserved_fee_cents(sell_gross, rates)
        actual = max(actual, (buy_gross - sell_gross + fees) / (100 * mid_notional))
    return float(max(actual, baseline))
