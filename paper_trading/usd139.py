"""On-demand virtual currency settlement. No live broker or external transfers."""
from decimal import Decimal as D, ROUND_FLOOR
from paper_trading.native_currency import NativeInputError, NativeQuote, FeePolicy
from paper_trading.native_valuation import amounts
from paper_trading.v2_market import Book

USD = ("kraken","USD")
ROUTES = {"USDT":"kraken:USDTZUSD", "EUR":"kraken:ZEURZUSD"}
MODE = "paper_usd_on_demand_139"


def enabled(plan):
    return plan.get("cash_mode") == MODE


ENTRY_QUOTES = frozenset(("USD","USDT"))


def entry_allowed(plan,currency):
    """New USD-wallet positions only. Legacy balances, marks, replay and sales stay valid."""
    return not enabled(plan) or currency in ENTRY_QUOTES


def active(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_epoch'").fetchone():
        return False
    return bool(db.execute("SELECT 1 FROM native_epoch WHERE json_extract(plan_json,'$.cash_mode')=?", (MODE,)).fetchone())


def check(ok):
    if not ok:
        raise NativeInputError("native_depth_consumed_or_insufficient_l2")


def convert(currency, delta, fx, now):
    check(currency in ROUTES and fx is not None and
          (fx.venue,fx.market,fx.base,fx.currency)==("kraken",ROUTES[currency],currency,"USD"))
    fx.validate(now)
    b = fx.book
    check(b.received_at is not None and max(b.bid_at,b.ask_at)<=b.received_at<=now
          and now-min(b.bid_at,b.ask_at)<30 and b.ask-b.bid <= b.mid*D(".005"))
    buy = delta < 0
    qty = abs(delta)
    price, size, stamp = (b.ask,b.ask_size,b.ask_at) if buy else (b.bid,b.bid_size,b.bid_at)
    check(0 < qty <= size)
    policy = FeePolicy(D(".002"), D(".05"), D(".0005"), D(".01"))
    try:
        _, gross, fee = amounts("buy" if buy else "sell", qty*price, policy)
    except NativeInputError:
        check(False)  # historical rejection reason preserved for the FX leg
    usd = (-gross if buy else gross)-fee
    return dict(mode=MODE, currency=currency, market=fx.market, side="buy" if buy else "sell",
                quantity=str(qty), gross_usd=str(gross), fee_usd=str(fee), delta_usd=str(usd),
                level=format(price.normalize(),"f"), available=str(size), stamp=stamp, book=b.record())


def capacity(amount, currency, fx, now):
    if currency=="USD" or amount<=D(".06"):
        return amount if currency=="USD" else D(0)
    check(fx is not None)
    fx.validate(now)
    return min(fx.book.ask_size, (amount-D(".06"))/(fx.book.ask*D("1.002501")))


def delta(fill, leg, now):
    return D(convert(fill.currency,fill.cash_delta,leg,now)["delta_usd"])


def consume(r, depth):
    key=("kraken",r["market"],r["side"],r["level"])
    spent,last=depth.get(key,(D(0),0))
    total=spent+D(r["quantity"])
    check(last<=r["stamp"] and total<=D(r["available"]))
    depth[key]=(total,r["stamp"])
    return key,total


def checked_volume(db, r, projected=None):
    """Reprice a known FX leg with prior depletion. Never write to the ledger."""
    key=("kraken",r["market"],r["side"],r["level"])
    depth = {} if projected is None else projected
    if key not in depth:
        old=db.execute("SELECT spent,observed FROM native_depth_usage WHERE venue=? AND market=? AND side=? AND price=?",key).fetchone()
        if old:
            depth[key] = (D(old[0]), old[1])
    return consume(r, depth)


def preview(db, fill, leg, now, *, projected=None):
    conversion = convert(fill.currency, fill.cash_delta, leg, now)
    checked_volume(db, conversion, projected)
    return D(conversion["delta_usd"])


def reserve(db,r):
    key,total=checked_volume(db,r)
    db.execute("INSERT OR REPLACE INTO native_depth_usage VALUES(?,?,?,?,?,?)",(*key,str(total),r["stamp"]))


def replay(receipt,fill,depth):
    r=receipt["usd_conversion"]
    b=r["book"]
    book=Book(*(D(b[k]) for k in ("bid","ask","bid_size","ask_size")),
              *(b[k] for k in ("bid_at","ask_at","received_at")))
    leg=NativeQuote("kraken",r["market"],fill.currency,"USD",book)
    check(convert(fill.currency,fill.cash_delta,leg,receipt["at"])==r)
    if fill.side=="buy":
        check(receipt["cost_fx"]["book"]==b and D(receipt["cost_usd"])==-D(r["delta_usd"]))
    consume(r,depth)
    return D(r["delta_usd"])


# Ceiling on aggregate bid-mark exposure plus the new debit. Never forces sales.
def crypto_entry(plan, venue):
    return enabled(plan) and venue in ("gate","mexc","kraken")


def headroom(equity, exposure):
    return max(D(0), equity*D(".25")-exposure).quantize(D(".01"),rounding=ROUND_FLOOR)


def entry_cash(equity, exposure, currency, fx, now):
    return entry_budget(headroom(equity, exposure), currency, fx, now)


def entry_budget(available, currency, fx, now):
    """Compute a conservative quote budget without charging a conversion."""
    if currency == "USD":
        return available
    if available <= D(".12"):
        return D(0)
    # Reserve room for upward cent roundings and the minimum commission.
    return max(D(0), capacity(available-D(".02"),currency,fx,now))


def fx_reserve(leg, debit):
    # Same conservative buffer used by authorization. Not a booked commission.
    return leg.book.ask/leg.book.bid-D(1)+D(".005")+D(".12")/(debit*leg.book.bid)


def liquidation(currency, amount, leg, now):
    return amount if currency=="USD" else D(convert(currency,amount,leg,now)["delta_usd"])
