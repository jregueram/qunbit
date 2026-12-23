"""Observed public L2 for native-currency inventory, with no ledger mutations."""
from dataclasses import dataclass
from decimal import Decimal as D, ROUND_FLOOR, ROUND_CEILING
from hashlib import sha256
import json
import math
import time

from paper_trading.native_currency import NativeInputError, decimal, FeePolicy
from paper_trading.market_orders import request_json, IDENTIFIER
from paper_trading.v2_market import Book, SCALE


def require(ok,reason):
    if not ok:raise NativeInputError(reason)


def fresh(t,now):
    require(type(t) in (int,float) and math.isfinite(t) and t>=0,"invalid_timestamp")
    require(t<=now,"future_timestamp")
    require(now-t<=60,"native_stale")


@dataclass(frozen=True)
class Level:
    price:D
    quantity:D
    at:float


@dataclass(frozen=True)
class L2:
    venue:str
    market:str
    base:str
    currency:str
    received:float
    bids:tuple
    asks:tuple
    proof:dict|None=None
    valid_until:float|None=None
    def validate(self,now):
        fresh(self.received,now)
        if self.proof is not None:
            from paper_trading.kraken_snapshot97 import verify_depth
            verify_depth(self,now)
        if self.venue=="alpaca_iex":
            from backend.alpaca_paper99 import SYMBOLS
            require(self.base in SYMBOLS and self.market=="alpaca_iex:"+self.base
                    and self.currency=="USD" and len(self.bids)==len(self.asks)==1,
                    "native_market_mismatch")
            require(self.valid_until is not None and now < self.valid_until
                    and now-min(self.bids[0].at,self.asks[0].at)<30,"native_stale")
        from paper_trading.native_fx124 import SOURCES,identity
        if self.venue in SOURCES:
            identity(self.venue,self.market,self.base)
            require(self.currency=="USD" and len(self.bids)==len(self.asks)==1 and self.proof is None,
                    "native_market_mismatch")
            require(self.valid_until is not None and now<self.valid_until
                    and self.bids[0].at==self.asks[0].at<=self.received
                    and self.valid_until<=self.bids[0].at+10,"native_stale")
        require(self.venue in ("kraken","gate","mexc","alpaca_iex",*SOURCES) and self.market.startswith(self.venue+":")
                and self.currency in ("USD","USDT","CHF","EUR") and self.base and self.base!=self.currency,
                "native_market_mismatch")
        for levels,reverse in ((self.bids,True),(self.asks,False)):
            require(0<len(levels)<=100,"missing_depth")
            prices=[]
            for l in levels:
                prices.append(decimal(l.price,positive=True))
                decimal(l.quantity,positive=True)
                require(type(l.at) in (int,float) and math.isfinite(l.at) and l.at>=0,"invalid_timestamp")
            require(prices==sorted(set(prices),reverse=reverse),"unordered_or_duplicate_depth")
            fresh(levels[0].at,now)
        require(self.bids[0].price<=self.asks[0].price,"crossed_book")
        return self
    def top(self,now):
        self.validate(now)
        b,a=self.bids[0],self.asks[0]
        return Book(b.price,a.price,b.quantity,a.quantity,b.at,a.at,self.received)


def fetch_l2(row,*,fetch=request_json,clock=time.time):
    if fetch is not request_json or row.get("venue") not in ("gate","kraken","mexc"):
        return _read(row,fetch,clock)
    from paper_trading.network141 import record,record_stale
    started=time.monotonic()
    ok=stale=False
    try:
        book=_read(row,fetch,clock)
        ok=True
        return book
    except NativeInputError as exc:
        stale=exc.reason=="native_stale"
        raise
    finally:
        duration=time.monotonic()-started
        if stale:
            record_stale(row["venue"],duration)
        else:
            record(row["venue"],duration,ok)


def _read(row,fetch,clock):
    """Fixed public endpoints only. Preserve original venue timestamps."""
    venue,market,symbol,base,currency=(row.get(k) for k in ("venue","market_key","market_id","base","quote"))
    from paper_trading.native_fx124 import SOURCES,top as spot
    if venue in SOURCES:return spot(row,clock)
    if venue=="alpaca_iex":
        from paper_trading.native_iex import top
        return top(row,clock)
    require(venue in ("kraken","gate","mexc") and isinstance(symbol,str)
            and IDENTIFIER.fullmatch(symbol) and market==venue+":"+symbol
            and isinstance(base,str) and row.get("manual_available") is True
            and currency in ("USD","USDT","CHF","EUR"),"invalid_catalog_identity")
    try:
        if venue=="kraken":
            r=fetch("https://api.kraken.com/0/public/Depth",{"pair":symbol,"count":20})
            require(isinstance(r,dict) and not r.get("error") and isinstance(r.get("result"),dict) and len(r["result"])==1,"provider_depth_missing")
            # A single book for another pair must never be relabelled as the USD settlement leg.
            if symbol=="USDTZUSD":
                require(symbol in r["result"],"provider_depth_invalid")
            data=next(iter(r["result"].values()))
            parse=lambda x:Level(decimal(x[0],positive=True),decimal(x[1],positive=True),float(x[2]))
        elif venue=="gate":
            from paper_trading.network141 import gate_book
            data=gate_book(symbol,request_json) if fetch is request_json else fetch("https://api.gateio.ws/api/v4/spot/order_book",{"currency_pair":symbol,"limit":20})
            stamp=float(data["update"])/1000
            parse=lambda x:Level(decimal(x[0],positive=True),decimal(x[1],positive=True),stamp)
        else:
            data=fetch("https://api.mexc.com/api/v3/depth",{"symbol":symbol,"limit":20})
            stamp=float(data["timestamp"])/1000
            parse=lambda x:Level(decimal(x[0],positive=True),decimal(x[1],positive=True),stamp)
        received=clock()
        book=L2(venue,market,base,currency,received,tuple(map(parse,data["bids"])),tuple(map(parse,data["asks"])))
        return book.validate(clock())
    except NativeInputError as exc:
        if exc.reason in ("invalid_amount","invalid_timestamp","unordered_or_duplicate_depth","crossed_book"):
            raise NativeInputError("provider_depth_invalid") from exc
        raise
    except (KeyError,IndexError,TypeError,ValueError,AttributeError,OverflowError) as exc:
        raise NativeInputError("provider_depth_invalid") from exc


def consume(book,side,quantity,now):
    book.validate(now)
    remaining=decimal(quantity,positive=True);parts=[];gross=D(0)
    require(side in ("buy","sell"),"invalid_side")
    for l in book.bids if side=="sell" else book.asks:
        # Never skip a stale better-priced level.
        fresh(l.at,now)
        take=min(l.quantity,remaining)
        gross+=take*l.price
        parts.append({"price":str(l.price),"quantity":str(take),"at":l.at})
        remaining-=take
        if not remaining:
            return gross,parts
    raise NativeInputError("insufficient_multilevel_depth")


def net_sale(book,quantity,policy,now):
    """Conservative hypothetical proceeds, not a fill or a cash credit."""
    require(isinstance(policy,FeePolicy),"native_fee_policy_missing")
    policy.validate()
    raw,parts=consume(book,"sell",quantity,now)
    gross=(raw*(1-policy.slippage)/policy.increment).to_integral_value(rounding=ROUND_FLOOR)*policy.increment
    fee=(max(gross*policy.fraction,policy.minimum)/policy.increment).to_integral_value(rounding=ROUND_CEILING)*policy.increment
    require(gross>fee,"cost_exceeds_gross")
    return {"market":book.market,"currency":book.currency,"quantity":str(quantity),"gross":str(gross),
            "fee":str(fee),"net":str(gross-fee),"received_at":book.received,"levels":parts,
            "policy":{k:str(getattr(policy,k)) for k in ("fraction","minimum","slippage","increment")}}


def mark_inventory(positions,books,policies,now,cross=None,cross_policy=None):
    """Aggregate market and cross depth exactly once; retain every position."""
    grouped={}
    for p in positions:
        key=p["market"];b=books.get(key)
        require(isinstance(b,L2) and (b.market,b.venue,b.base,b.currency)==
                (key,p["venue"],p["base"],p["quote"]) and b.currency in ("USD","USDT"),"native_market_mismatch")
        require(type(p["units"]) is int and p["units"]>0 and p["scale"]==SCALE,"invalid_native_precision")
        grouped[key]=grouped.get(key,D(0))+D(p["units"])/SCALE
    values={"USD":D(0),"USDT":D(0)};legs=[]
    for key in sorted(grouped):
        require(key in policies,"native_fee_policy_missing")
        r=net_sale(books[key],grouped[key],policies[key],now)
        values[r["currency"]]+=D(r["net"]);legs.append(r)
    conversion=None
    if values["USDT"]:
        require(isinstance(cross,L2) and (cross.base,cross.currency)==("USDT","USD") and cross.market not in grouped,
                "invalid_or_reused_valuation_cross")
        conversion=net_sale(cross,values["USDT"],cross_policy,now)
    total=values["USD"]+(D(conversion["net"]) if conversion else D(0))
    body={"kind":"native_l2_net_liquidation_mark_not_fill","at":now,"reference":"USD","net_usd":str(total),
          "native_net":{k:str(v) for k,v in values.items()},"positions":legs,"cross":conversion,
          "settlement_authorized":False}
    return dict(body,sha256=sha256(json.dumps(body,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest())
