"""Spot-only owner simulation. Separate books, shared USD cash, no broker orders."""
from decimal import Decimal as D
import threading
import time
import math
from paper_trading.native_currency import NativeInputError

PAIRS=("EURUSD","GBPUSD","AUDUSD","NZDUSD")
SOURCES={"ibkr_demo":"IBKR demo BBO","dukascopy":"JForex demo BBO","saxo_sim":"Saxo SIM BBO"}
LOCK=threading.Lock()
_books={}
_bars={}
SAXO_LOTS=dict(EURUSD=1000,GBPUSD=1000,AUDUSD=1000,NZDUSD=1000,XAGUSD=10,XAUUSD=1)


def lot(venue,symbol):
    if venue=="saxo_sim" and symbol in SAXO_LOTS:return D(SAXO_LOTS[symbol])
    if venue in ("ibkr_demo","dukascopy") and symbol in PAIRS:return D(1)
    raise NativeInputError("native_catalog_identity")


def identity(venue,market,base):
    symbol=market.split(":")[-1]
    if market!=venue+":"+base+"USD":raise NativeInputError("native_market_mismatch")
    return lot(venue,symbol)


def add_bar(venue,symbol,closed,price,known):
    lot(venue,symbol)
    if not (0<closed<=known and closed%300==0 and math.isfinite(price) and price>0):return
    with LOCK:
        data=_bars.setdefault((venue,symbol),{})
        data.setdefault(closed,(closed,float(price),known))
        if len(data)>160:del data[min(data)]


def history(venue,symbol,now):
    with LOCK:
        data=_bars.get((venue,symbol),{})
        end=int(now//300)*300
        bars=[]
        for t in range(end,end-142*300,-300):
            if t not in data or data[t][2]>now:break
            bars.append(data[t])
        return list(reversed(bars)) if len(bars)>=52 else []


def clear(venue):
    with LOCK:
        for key in list(_books):
            if key[0]==venue:del _books[key]


def publish(venue,symbol,stamp,bid,ask,bsize,asize,received):
    from paper_trading.native_l2_depth88 import Level,L2
    step=lot(venue,symbol)
    if not 0<=received-stamp<10:return False
    def level(price,size):
        return Level(D(str(price)),D(str(size)),stamp)
    book=L2(venue,venue+":"+symbol,symbol[:-3],"USD",received,
            (level(bid,bsize),),(level(ask,asize),),valid_until=stamp+10).validate(received)
    with LOCK:
        old=_books.get((venue,symbol))
        if old is not None and old.valid_until>=book.valid_until:return False
        _books[venue,symbol]=book
    return True


def top(row,clock):
    k=(row["venue"],row["market_id"])
    if k[0]=="saxo_sim":
        from backend.broker_feeds124 import saxo_refresh
        try:saxo_refresh(k[1])
        except (ValueError,OSError,KeyError,TypeError) as exc:raise NativeInputError("provider_depth_missing") from exc
    with LOCK:book=_books.get(k)
    if book is None or book.market!=row["market_key"]:raise NativeInputError("missing_depth")
    return book.validate(clock())


def eligible(authority,now):
    if not getattr(authority,"operational",False) or getattr(authority,"scope",None)!="owner":
        return {}
    with LOCK:books=list(_books.items())
    rows={}
    for (venue,symbol),book in books:
        try:book.validate(now)
        except NativeInputError:
            if venue!="saxo_sim" or not 0<=now-book.received<300:continue
        step=str(lot(venue,symbol))
        rows[book.market]=dict(venue=venue,market_id=symbol,market_key=book.market,base=book.base,
                quote="USD",asset_class="metal" if symbol.startswith("XA") else "forex",
                manual_available=True,quantity_step=step,min_quantity=step,min_quote="1",
                ask=str(book.asks[0].price),catalog_observed_at=book.received)
    return rows


def summary(venue):
    now=time.time()
    with LOCK:books=list(_books.items())
    return {s:dict(received_at=b.received,valid_until=b.valid_until,
                       bars=len(history(v,s,now))) for (v,s),b in books if v==venue}
