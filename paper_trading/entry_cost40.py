"""Counterfactual cash flows for the owner USD wallet, based on the decision book."""
from decimal import Decimal as D, ROUND_CEILING, localcontext
from paper_trading import usd139
from paper_trading.native_currency import decimal, round_step, FeePolicy

CENT = D(".01")
# Observer contract freezes usd139.py byte for byte. This inverse model is
# checked against usd139.convert and has no authority to change settlement.
FX_POLICY = FeePolicy(D(".002"), D(".05"), D(".0005"), CENT)


def gross_for(net, policy):
    """Smallest rounded sale gross with proceeds >= net, including a rounded fee."""
    policy.validate()
    step = policy.increment
    target = round_step(decimal(net, positive=True), step, ROUND_CEILING)
    return round_step(max(target + policy.minimum, target/(1-policy.fraction)), step, ROUND_CEILING)


def sell_threshold(paid, profit, qty, policy, fx_bid=None):
    """Conditional required average bid, before tick rounding; never an order."""
    with localcontext() as ctx:
        ctx.prec = 40
        ctx.rounding = ROUND_CEILING
        net = paid + profit
        if fx_bid is not None:
            conversion = FX_POLICY
            net = gross_for(net, conversion)/(fx_bid*(1-conversion.slippage))
        return gross_for(net, policy)/(qty*(1-policy.slippage))


def explain(terms, quantity, *, selected):
    receipt = dict(execution_authority=False, at=terms.now, currency=terms.currency,
                   basis="selected" if selected else "requested_before_size_limits",
                   quantity=str(quantity))
    if terms.side != "buy" or terms.held or not terms.on_demand or terms.currency not in usd139.ENTRY_QUOTES:
        return dict(receipt, status="unavailable")
    try:
        qty = decimal(quantity, positive=True)
        buy = terms._settle("buy", qty, terms.policy)
        sale = terms._settle("sell", qty, terms.policy)
        paid, received = -buy.cash_delta, sale.cash_delta
        fx_mid, fx_fee, fx_bid = D(1), D(0), None
        if terms.currency != "USD":
            if not terms.fx:
                return dict(receipt, status="missing_fx")
            first, second = [usd139.convert(terms.currency, x.cash_delta, terms.fx, terms.now)
                             for x in (buy, sale)]
            for leg in (first, second):
                usd139.checked_volume(terms.db, leg)
            paid, received = -D(first["delta_usd"]), D(second["delta_usd"])
            fx_fee = D(first["fee_usd"]) + D(second["fee_usd"])
            fx_mid, fx_bid = terms.fx.book.mid, terms.fx.book.bid
        fee = buy.fee + sale.fee
        spread = qty*(terms.q.book.ask-terms.q.book.bid)
        other = buy.gross-sale.gross-spread
        loss = paid-received
        fx_other = loss-(fee+spread+other)*fx_mid-fx_fee
        # The last two prices assume the same conversion bid and fees. No
        # forecast of future liquidity, timing or profit is made.
        prices = [sell_threshold(paid, p, qty, terms.policy, fx_bid) for p in (D(0), CENT)]
        return dict(receipt, status="priced", debit_usd=str(paid), instant_exit_usd=str(received),
                    asset_fees_quote=str(fee), asset_fees_usd_at_mid=str(fee*fx_mid),
                    spread_usd_at_mid=str(spread*fx_mid), depth_slip_rounding_usd_at_mid=str(other*fx_mid),
                    fx_fees_usd=str(fx_fee), fx_spread_slip_rounding_usd=str(fx_other),
                    roundtrip_usd=str(loss), fx_bid=str(fx_bid) if fx_bid else None,
                    break_even_average_bid=str(prices[0]), positive_cent_average_bid=str(prices[1]),
                    required_gain_over_ask=str(prices[1]/terms.q.book.ask-1))
    except (ValueError, ArithmeticError, TypeError, KeyError) as exc:
        return dict(receipt, status=getattr(exc, "reason", "invalid_inputs"))
