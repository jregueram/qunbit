"""Pure native paper cash flows and a read-only adapter for frozen depth.

All amounts are Decimal. No orders or reservations. A valuation is conditional
on the supplied observations, not evidence that a fill occurred.
"""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from paper_trading.native_currency import (
    FeePolicy, NativeInputError, Settlement, decimal, round_step,
)
from paper_trading.native_l2_depth88 import fresh

COST_VERSION = "native_economics_v1"


def require(ok, reason):
    if not ok:
        raise NativeInputError(reason)


def charge(gross, policy):
    policy.validate()
    return round_step(max(policy.minimum, gross * policy.fraction), policy.increment, ROUND_CEILING)


def amounts(side, notional, policy, *, min_notional=0):
    """Apply slip once to actual levels. The venue minimum precedes cash rounding."""
    policy.validate()
    require(side in ("buy", "sell"), "invalid_side")
    buy = side == "buy"
    adjusted = notional * (1 + policy.slippage if buy else 1 - policy.slippage)
    require(adjusted >= decimal(min_notional), "min_notional")
    gross = round_step(adjusted, policy.increment, ROUND_CEILING if buy else ROUND_FLOOR)
    fee = charge(gross, policy)
    require(gross > fee, "cost_exceeds_gross")
    return adjusted, gross, fee


def check_lot(quantity, lot_step, min_quantity):
    qty = decimal(quantity, positive=True)
    step = decimal(lot_step, positive=True)
    require(qty % step == 0 and qty >= decimal(min_quantity, positive=True), "min_lot")
    return qty


def from_notional(quote, side, quantity, notional, policy, min_notional):
    minimum = decimal(min_notional, positive=True)
    adjusted, gross, fee = amounts(side, notional, policy, min_notional=minimum)
    return Settlement(quote.venue, quote.market, quote.base, quote.currency, side,
                      quantity, adjusted / quantity, gross, fee)


def top_terms(quote, side, quantity, now, policy, *, lot_step, min_quantity, min_notional):
    """Legacy one-level tickets. Real fills still require the ledger's capacity check."""
    quote.validate(now)
    qty = check_lot(quantity, lot_step, min_quantity)
    b = quote.book
    price, capacity = (b.ask, b.ask_size) if side == "buy" else (b.bid, b.bid_size)
    require(qty <= capacity, "missing_depth")
    return from_notional(quote, side, qty, qty * price, policy, min_notional)


def usage_for(db, quote, side, levels):
    """Snapshot spent volume at the relevant prices. This function only reads."""
    keys = tuple(format(level.price.normalize(), "f") for level in levels)
    sql = """SELECT price,spent,observed FROM native_depth_usage
             WHERE venue=? AND market=? AND side=? AND price IN (""" + ",".join("?" for _ in keys) + ")"
    return {k: (str(v), t) for k, v, t in db.execute(sql, (quote.venue, quote.market, side, *keys))}


def consume_levels(side, quantity, levels, now, *, previous=None):
    """A pure, all-or-nothing sweep. Do not assume replenishment when timestamps change."""
    require(side in ("buy", "sell"), "invalid_side")
    remaining = decimal(quantity, positive=True)
    previous = previous or {}
    raw, parts, last = D(0), [], None
    for level in levels:
        price = decimal(level.price, positive=True)
        size = decimal(level.quantity, positive=True)
        if now is not None:  # undated historical top-only estimates cannot be promoted
            fresh(level.at, now)
        require(last is None or (price > last if side == "buy" else price < last),
                "unordered_or_duplicate_depth")
        last = price
        key = format(price.normalize(), "f")
        old = previous.get(key)
        require(old is None or level.at >= old[1], "native_book_regression")
        spent = decimal(old[0]) if old else D(0)
        take = min(remaining, max(D(0), size-spent))
        if take:
            parts.append(dict(price=key, quantity=str(take), observed=level.at,
                              available=str(size), previous_spent=str(spent)))
            raw += price * take
            remaining -= take
        if not remaining:
            break
    require(not remaining, "native_depth_consumed_or_insufficient_l2")
    return raw, parts


def price_levels(quote, side, quantity, levels, now, policy, *,
                 lot_step, min_quantity, min_notional, previous=None):
    """Uniform terms for an observed book, scanner, quotation and execution."""
    qty = check_lot(quantity, lot_step, min_quantity)
    raw, parts = consume_levels(side, qty, levels, now, previous=previous)
    return from_notional(quote, side, qty, raw, policy, min_notional), parts


def round_trip(buy, sell):
    require(buy.side == "buy" and sell.side == "sell" and
            (buy.venue, buy.market, buy.currency, buy.quantity) ==
            (sell.venue, sell.market, sell.currency, sell.quantity), "unmatched_round_trip")
    return buy.cash_delta + sell.cash_delta


def capture_inputs(q, depth, policy, now, leg, *, db=None, account_usd=None):
    """Seal dated, public levels with exact precision and per-price depletion.

    Missing depletion, FX or rules are limitations. No reading is reconstructed
    later from the then-current ledger.
    """
    from paper_trading import usd139
    from paper_trading.native_l2_depth88 import Level

    def frozen(quote, side, levels):
        return dict(levels=[[str(x.price), str(x.quantity), x.at] for x in levels],
                    prior=usage_for(db, quote, side, levels) if db is not None else None)

    result = dict(version=COST_VERSION, increment=str(policy.increment), at=now,
                  policy_fraction=str(policy.fraction), book=q.book.record(),
                  venue=q.venue, market=q.market, base=q.base, currency=q.currency,
                  valid_until=depth.valid_until,
                  buy=frozen(q, "buy", depth.asks), sell=frozen(q, "sell", depth.bids))
    if account_usd is not None:
        result["account_usd"] = str(decimal(account_usd, positive=True))
    if q.currency != "USD" and leg is not None:
        b = leg.book
        result["fx"] = dict(venue=leg.venue, market=leg.market, base=leg.base, currency=leg.currency,
                            book=b.record(), on_demand=db is not None and usd139.active(db),
                            buy=frozen(leg, "buy", (Level(b.ask, b.ask_size, b.ask_at),)),
                            sell=frozen(leg, "sell", (Level(b.bid, b.bid_size, b.bid_at),)))
    return result


def prudent_ceiling(equity_usd, used, target, combined, effective, weight, equity_quote, currency, leg, now):
    """Shadow-only ceiling across venues. Preserve existing inventory and every stricter guard."""
    from paper_trading import usd139
    meta = dict(version="aggregate_reduced_target_v1", execution_authority=False)
    try:
        capital = decimal(equity_usd, positive=True)
        prior = decimal(used)
        requested, factor = decimal(target), decimal(combined)
        proposed, current = decimal(effective), decimal(weight)
        require(currency in usd139.ENTRY_QUOTES and max(requested, factor, proposed, current) <= 1,
                "invalid_shadow_target")
        limit = min(D(".25"), requested) * factor
        remaining = max(D(0), capital*limit-prior).quantize(D(".01"), rounding=ROUND_FLOOR)
        available = usd139.entry_budget(remaining, currency, leg, now)
        proposed_debit = max(D(0), proposed-current) * decimal(equity_quote, positive=True)
        budget = min(proposed_debit, available)
        return dict(meta, limit_fraction=str(limit), exposure_usd=str(prior),
                    remaining_usd=str(remaining), maximum_addition_quote=str(budget),
                    before_quote=str(proposed_debit), currency=currency,
                    effective_target=str(current+budget/decimal(equity_quote, positive=True)))
    except (ValueError, ArithmeticError, TypeError, AttributeError):
        return dict(meta, reason="missing_or_invalid_shadow_terms", maximum_addition_quote="0")
