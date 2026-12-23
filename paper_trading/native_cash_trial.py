"""Counterfactual virtual funding of free USDT sleeves, using the observed USD ask."""
from decimal import Decimal as D, ROUND_FLOOR
from paper_trading.native_cash_allocation95 import CROSS, terms
from paper_trading.native_currency import FeePolicy, NativeInputError


def quote_trial(cash, cross, now, fee_minimum, rules):
    if cross is None or (cross.venue,cross.market,cross.base,cross.currency)!=CROSS:
        return {"status":"missing_conversion"}
    cross.validate(now)
    if not D(".98")<=cross.book.bid<=cross.book.ask<=D("1.02"):
        return {"status":"cross_outside_policy"}
    usd=cash.get(("kraken","USD"),D(0))
    wallets={v:cash.get((v,"USDT"),D(0)) for v in ("gate","mexc")}
    target=(usd+sum(wallets.values())*cross.book.bid)/3
    budget=usd-target
    deficits={v:max(D(0),target/cross.book.ask-amount) for v,amount in wallets.items()}
    if budget<=0 or not sum(deficits.values()):
        return {"status":"no_distributable_usd"}
    policy=FeePolicy(D(".002"),D(fee_minimum),D(".0005"),D(".01"))
    try:
        fill=terms(cross,policy,rules,budget,now)
    except NativeInputError as exc:
        return {"status":exc.reason}
    gate=(fill.quantity*deficits["gate"]/sum(deficits.values())).quantize(D(".00000001"),rounding=ROUND_FLOOR)
    allocations={"gate":gate,"mexc":fill.quantity-gate}
    scenarios=[]
    for transfer_cost in (D(0),D(".5"),D(1)):
        if any(0<a<=transfer_cost for a in allocations.values()):continue
        after={v:str(wallets[v]+a-(transfer_cost if a else 0)) for v,a in allocations.items()}
        after_usd=usd-fill.gross-fill.fee
        loss=usd+sum(wallets.values())*cross.book.bid-after_usd-sum(map(D,after.values()))*cross.book.bid
        scenarios.append(dict(assumed_cost_usdt_per_destination=str(transfer_cost),
            kraken_usd=str(after_usd),available_usdt=after,valuation_cost_usd=str(loss)))
    return dict(status="shadow_quote",at=now,ask=str(cross.book.ask),bid=str(cross.book.bid),
                fee_usd=str(fill.fee),before={v:str(n) for v,n in wallets.items()},
                before_kraken_usd=str(usd),scenarios=scenarios)
