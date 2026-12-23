"""Veto only. Reprice the opening lot under a single adverse five-minute move."""
from decimal import Decimal as D

from paper_trading import usd139
from paper_trading.native_currency import NativeInputError, decimal
from paper_trading.native_execution_depth import l2_terms
from paper_trading.native_position_protection import LIMIT
from paper_trading.native_valuation import amounts


def stress_components(closes):
    """Keep both estimates pre-signal. A known last drop can only add risk."""
    if len(closes) != 32:
        raise ValueError("incomplete history")
    prices = [decimal(p, positive=True) for p in closes]
    moves = [1 - b / a for a, b in zip(prices[:-2], prices[1:-1])]
    losses = [x for x in moves if x > 0]
    def rms(values):
        return (sum((x*x for x in values), D(0)) / max(1, len(values))).sqrt()
    return rms(losses), len(losses), rms(moves), max(D(0), 1 - prices[-1]/prices[-2])


def assess(terms, series, quantity):
    """Read the same depth transaction as sizing. No reservations or new orders."""
    out = dict(version="downside_liquidation_28", at=terms.now,
               quantity=str(quantity), currency=terms.currency, limit=str(LIMIT),
               execution_authority=False, reason="entry_loss_unverified")
    try:
        if (terms.side != "buy" or terms.held or not terms.protect_entry or
                terms.currency not in usd139.ENTRY_QUOTES or not terms.on_demand):
            return out
        bars = series[-32:]
        if (any(not t <= known <= terms.now for t, _, known in bars)
                or any(b[0]-a[0] != 300 for a, b in zip(bars, bars[1:]))):
            return out
        downside, count, movement, last_drop = stress_components([p for _, p, _ in bars])
        shock = max(downside, movement, last_drop)
        out.update(prior_downside=str(downside), prior_movement=str(movement), last_drop=str(last_drop))
        qty = decimal(quantity, positive=True)
        buy, _ = l2_terms(terms.db, terms.q, terms.depth, "buy", qty, terms.now,
                          terms.policy, **terms.rules)
        _, parts = l2_terms(terms.db, terms.q, terms.depth, "sell", qty, terms.now,
                            terms.policy, **terms.rules)
        bid = terms.q.book.bid
        first = parts[0]
        available = (D(first["available"]) - D(first["previous_spent"])
                     if D(first["price"]) == bid else D(0))
        out.update(declines=count, shock=str(shock), bid=str(bid), unspent=str(available))
        if available < qty:
            return dict(out, reason="entry_exit_depth27")
        if shock >= 1:
            return dict(out, reason="entry_loss_stress27")
        _, gross, fee = amounts("sell", qty * bid * (1 - shock), terms.policy,
                                 min_notional=terms.rules["min_notional"])
        paid, net = -buy.cash_delta, gross - fee
        if terms.currency != "USD":
            paid = -usd139.preview(terms.db, buy, terms.fx, terms.now)
            conversion = usd139.convert(terms.currency, net, terms.fx, terms.now)
            usd139.checked_volume(terms.db, conversion)
            net = D(conversion["delta_usd"])
        floor = paid * (1 - LIMIT)
        return dict(out, cost_usd=str(paid), stressed_usd=str(net), floor_usd=str(floor),
                    reason="entry_loss_stress27" if net <= floor else None)
    except (NativeInputError, ArithmeticError, TypeError, ValueError, KeyError, IndexError):
        return out
