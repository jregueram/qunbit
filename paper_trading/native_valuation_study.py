"""Cost prospective candidates from frozen observations, never from a later portfolio."""
from decimal import Decimal as D
from types import SimpleNamespace

from paper_trading import usd139
from paper_trading.native_currency import FeePolicy, NativeInputError, NativeQuote, decimal
from paper_trading.native_l2_depth88 import Level, fresh
from paper_trading.native_valuation import (
    COST_VERSION, check_lot, consume_levels, from_notional, require, round_trip,
)
from paper_trading.v2_market import Book


def _book(raw):
    return Book(*(decimal(raw[k], positive=True) for k in ("bid","ask","bid_size","ask_size")),
                raw["bid_at"], raw["ask_at"], raw["received_at"])


def _side(currency, quote, cost, rate, side, limits):
    buy = side == "buy"
    key = "ask" if buy else "bid"
    policy = FeePolicy(decimal(cost.get("policy_fraction", rate)), decimal(cost["minimum_fee"]),
                       decimal(cost["slippage"]), decimal(cost.get("increment", ".01"), positive=True))
    policy.validate()
    rules = dict(lot_step=decimal(cost["step"], positive=True),
                 min_quantity=decimal(cost["min_quantity"], positive=True),
                 min_notional=decimal(cost["min_notional"], positive=True))
    if "increment" not in cost:
        limits.add("legacy_cent_increment")
    exact = cost.get("version") == COST_VERSION
    if exact:
        raw = cost["book"]
        require(cost["currency"] == currency and all(
            float(quote[k]) == float(raw[k]) for k in ("bid","ask","bid_size","ask_size")),
            "native_market_mismatch")
        book, now = _book(raw), cost["at"]
        require(cost.get("valid_until") is None or now < cost["valid_until"], "native_stale")
        identity = NativeQuote(cost["venue"], cost["market"], cost["base"], currency, book)
        identity.validate(now)
        levels = tuple(Level(decimal(p, positive=True), decimal(v, positive=True), t)
                       for p,v,t in cost[side]["levels"])
        require(0 < len(levels) <= 100 and
                levels[0] == Level(getattr(book,key), getattr(book,key+"_size"), getattr(book,key+"_at")),
                "native_l2_identity")
        require(all(level.at <= book.received_at for level in levels), "future_timestamp")
        previous = cost[side].get("prior")
        if previous is None:
            limits.add("prior_volume_unknown")
        if len(levels) == 1:
            limits.add("top_only")
        bid, ask = book.bid, book.ask
    else:
        # Older study records contain only displayed volume. Preserve their
        # mathematical quote estimate, never upgrade it to a USD cash outcome.
        limits.add("top_only")
        bid, ask = (decimal(quote[k], positive=True) for k in ("bid","ask"))
        require(bid <= ask, "crossed_book")
        stamp = quote.get(key+"_at")
        now = quote.get("observed_at", quote.get("received_at"))
        if now is None or stamp is None:
            limits.add("timestamp_unknown")
            now = None
        else:
            fresh(stamp, now)
        levels = (Level(ask if buy else bid, decimal(quote[key+"_size"], positive=True), stamp),)
        identity = SimpleNamespace(venue=None, market=None, base=None, currency=currency)
        previous = None
    return SimpleNamespace(policy=policy, rules=rules, q=identity, at=now, side=side, levels=levels,
                           previous=previous, mid=(bid+ask)/2, touch=ask if buy else bid,
                           fx=cost.get("fx"), cap=cost.get("account_usd"))


def _flow(ctx, qty, *, sizing=False):
    if not sizing:
        check_lot(qty, ctx.rules["lot_step"], ctx.rules["min_quantity"])
    raw, parts = consume_levels(ctx.side, qty, ctx.levels, ctx.at, previous=ctx.previous)
    minimum = D("1e-20") if sizing else ctx.rules["min_notional"]
    return from_notional(ctx.q, ctx.side, qty, raw, ctx.policy, minimum), parts


def _usd(ctx, fill):
    if fill.currency == "USD":
        return fill.cash_delta, D(1), None
    fx = ctx.fx
    require(fx and fx.get("on_demand") is True, "fx_unavailable")
    q = NativeQuote(fx["venue"], fx["market"], fx["base"], fx["currency"], _book(fx["book"]))
    b = q.book
    require(max(b.bid_at,b.ask_at) <= b.received_at <= ctx.at and
            ctx.at-min(b.bid_at,b.ask_at) < 30, "fx_stale")
    require(abs(fill.cash_delta) <= (b.ask_size if fill.cash_delta < 0 else b.bid_size), "fx_depth_unavailable")
    conversion = usd139.convert(fill.currency, fill.cash_delta, q, ctx.at)
    prior = fx[conversion["side"]].get("prior")
    require(prior is not None, "fx_consumption_unknown")
    usage = {(q.venue,q.market,conversion["side"],p):(decimal(spent), at)
             for p,(spent,at) in prior.items()}
    try:
        usd139.consume(conversion, usage)
    except NativeInputError as exc:
        raise NativeInputError("fx_depth_consumed") from exc
    return D(conversion["delta_usd"]), q.book.mid, conversion


def _choose(ctx, budget, target):
    step = ctx.rules["lot_step"]
    desired = budget / ctx.touch
    available = sum(x.quantity for x in ctx.levels)
    lo, hi = 0, int(min(desired, available)//step)
    while lo < hi:
        mid = (lo+hi+1)//2
        try:
            trial, _ = _flow(ctx, step*mid, sizing=True)
            fits = -trial.cash_delta <= budget
            if fits and ctx.cap is not None:
                try:
                    debit = -_usd(ctx, trial)[0]
                except NativeInputError:
                    # Preserve local-currency diagnostics when FX is absent.
                    pass
                else:
                    fits = debit <= decimal(ctx.cap)*target
        except NativeInputError as exc:
            if exc.reason == "cost_exceeds_gross":
                fits = True
            elif exc.reason == "native_depth_consumed_or_insufficient_l2":
                fits = False
            else:
                raise
        if fits:
            lo = mid
        else:
            hi = mid-1
    return step*lo, desired


def _record(fill, parts):
    return dict(quantity=str(fill.quantity), gross=str(fill.gross), fee=str(fill.fee),
                cash_delta=str(fill.cash_delta), parts=parts)


def _cash():
    return dict.fromkeys(("gross_return","spread","commission","fill_ratio","slippage","funding","compute_cost"), 0.)


def _evaluate(opened, closed, capital, target, result, limits):
    if not target:
        result.update(reason="cash", net_profit_quote="0", net_profit_usd="0", stressed_net_profit_usd="0")
        return _cash()
    qty, desired = _choose(opened, capital*target, target)
    if not qty:
        result.update(reason="insufficient_budget_or_depth", net_profit_quote="0")
        limits.add("unfilled_entry")
        return _cash()
    try:
        buy, entry_parts = _flow(opened, qty)
    except NativeInputError as exc:
        if exc.reason not in ("min_lot", "min_notional", "cost_exceeds_gross"):
            raise
        result.update(reason=exc.reason, net_profit_quote="0")
        limits.add("unfilled_entry")
        return _cash()
    result.update(entry=_record(buy, entry_parts), inventory_quantity=str(qty), inventory_risk=True)
    if isinstance(closed, Exception):
        raise closed
    if opened.at is not None and closed.at is not None:
        require(closed.at >= opened.at, "exit_before_entry")
    sell, exit_parts = _flow(closed, qty)
    net = round_trip(buy, sell)
    result.update(exit=_record(sell, exit_parts), reason="quote_estimate", net_profit_quote=str(net),
                  inventory_quantity="0", inventory_risk=False)
    gross = qty*(closed.mid-opened.mid)
    spread = qty*(opened.touch-opened.mid+closed.mid-closed.touch)
    slip = (buy.gross-qty*opened.touch)+(qty*closed.touch-sell.gross)
    fees = buy.fee+sell.fee
    require(gross-spread-slip-fees == net, "native_cost_reconciliation")
    if buy.currency != "USD" and (not opened.fx or not closed.fx):
        limits.add("fx_unavailable")
        result["unconverted_currency"] = buy.currency
    if not limits:
        try:
            paid, entry_fx, conversion_in = _usd(opened, buy)
            received, exit_fx, conversion_out = _usd(closed, sell)
        except (NativeInputError, KeyError, ValueError, ArithmeticError, TypeError) as exc:
            limits.add(getattr(exc, "reason", "invalid_conversion"))
            result["unconverted_currency"] = buy.currency
        else:
            # Stress doubles each actual friction exactly once, including FX,
            # versus same-time midpoints. No debit for a mere FX reserve.
            gross_usd = qty*(closed.mid*exit_fx-opened.mid*entry_fx)
            net_usd = paid+received
            result.update(reason="paired_paper_valuation", net_profit_usd=str(net_usd),
                          stressed_net_profit_usd=str(net_usd-(gross_usd-net_usd)),
                          usd_debit=str(-paid), usd_credit=str(received),
                          conversion_in=conversion_in, conversion_out=conversion_out)
    return dict(gross_return=float(gross/capital), spread=float(spread/capital),
                commission=float(fees/capital), fill_ratio=float(min(1,qty/desired)),
                slippage=float(slip/capital), funding=0., compute_cost=0.)


def outcomes(entry, exit_quote, exit_fee, *, exit_cost=None, detail=None):
    """Keep the paired cohort incomplete if any purchased inventory cannot exit."""
    capital = decimal(entry["equity_quote"], positive=True)
    currency = entry["reference"]
    require(currency in ("USD","USDT","EUR"), "unsupported_route")
    detail = {} if detail is None else detail
    detail.update(version=COST_VERSION, currency=currency, methods={}, allow_usd_promotion=False)
    limits, scores = set(), {}
    rules = entry["native_cost"]
    if not exit_cost:
        limits.add("exit_rules_unverified")
        exit_cost = {k:rules[k] for k in ("step","min_quantity","min_notional","minimum_fee","slippage","increment")
                     if k in rules}
    bad = (ValueError, TypeError, KeyError, ArithmeticError)
    try:
        opening = _side(currency, entry["quote"], rules, entry["fee_one_way"], "buy", limits)
    except bad as exc:
        detail["limitations"] = [getattr(exc, "reason", "invalid_entry_data")]
        return None
    try:
        closing = _side(currency, exit_quote, exit_cost, exit_fee, "sell", limits)
    except bad as exc:
        closing = exc
    for method, weight in entry["targets"].items():
        target = decimal(weight)
        require(target <= 1, "invalid allocation")
        result = dict(inventory_quantity="0", inventory_risk=False, net_profit_usd=None,
                      stressed_net_profit_usd=None)
        detail["methods"][method] = result
        local = set(limits)
        try:
            scores[method] = _evaluate(opening, closing, capital, target, result, local)
        except bad as exc:
            result["reason"] = getattr(exc, "reason", "invalid_observation")
            local.add(result["reason"])
        result["limitations"] = sorted(local)
    all_limits = sorted({reason for m in detail["methods"].values() for reason in m["limitations"]})
    detail["limitations"] = all_limits
    complete = len(scores) == len(entry["targets"]) and bool(scores)
    detail["allow_usd_promotion"] = complete and not all_limits and currency in ("USD","USDT")
    return scores if complete else None
