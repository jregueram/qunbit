"""Research-only Kraken L2 state, proved by the exchange checksum at event time."""
from decimal import Decimal as D
import math
from paper_trading import kraken_snapshot97 as k
from paper_trading.native_currency import decimal
from paper_trading.native_l2_depth88 import fresh

PAIR="USDT/USD"
KEY="kraken:USDTZUSD"
IDENTITY=("kraken",KEY,"USDT","USD")
SOURCE="research_fx25_kraken_v2_book_update"
MAX_EVENTS=24


def check(ok):
    if not ok:raise ValueError("fx25_invalid_sequence")


def number(x,positive):
    check(isinstance(x,(int,D)) and not isinstance(x,bool))
    v=decimal(x,positive=positive)
    check(-24<=v.as_tuple().exponent<=16)
    return format(v,"f")


def parse(data,stamp):
    check(data["symbol"]==PAIR)
    crc=data["checksum"]
    check(type(crc) in (int,D) and crc==int(crc) and 0<=crc<2**32)
    event=dict(symbol=PAIR,timestamp=data["timestamp"],received=stamp,checksum=int(crc))
    for side in ("asks","bids"):
        levels=data.get(side,[])
        check(isinstance(levels,list) and len(levels)<=128)
        event[side]=[[number(v["price"],True),number(v["qty"],False)] for v in levels]
    check(event["asks"] or event["bids"])
    return event


def apply(previous,event):
    check(event["symbol"]==PAIR and previous["received"]<=event["received"])
    at=k.instant(event["timestamp"])
    check(k.instant(previous["timestamp"])<=at)
    fresh(at,event["received"])
    result=dict(source=k.SOURCE,market=KEY,symbol=PAIR,timestamp=event["timestamp"],
                received=event["received"],checksum=event["checksum"])
    check(event["asks"] or event["bids"])
    for side in ("asks","bids"):
        levels={D(px):[px,qty] for px,qty in previous[side]}
        check(isinstance(event[side],list) and len(event[side])<=128)
        for px,qty in event[side]:
            check(isinstance(px,str) and isinstance(qty,str))
            p=decimal(px,positive=True)
            if decimal(qty,positive=False)==0:levels.pop(p,None)
            else:levels[p]=[px,qty]
        result[side]=[levels[p] for p in sorted(levels,reverse=side=="bids")[:10]]
    # Both sides, in full, after every message, including repeated prices.
    k.checked_proof(result,IDENTITY,event["received"])
    return result


def bound(ack,sent):
    # Evidence of a consistent offset from two distinct, correlated requests.
    if len(ack)==2:return .100
    check(len(ack)==7 and all(type(v) in (int,float) and math.isfinite(v) for v in ack))
    out,wire,start,end,pin,pout,ain=ack
    check(0<=start<=end<=sent<=wire and wire-start<=1)
    check(end-start<=.25 and wire-sent<=.25 and pin<=pout<=ain<=out)
    low=max(pout-end,out-wire)
    high=min(pin-start,ain-sent)
    check(.100<out-wire and .100<pout-end and low<=high<=2)
    return high


def wait_local(at,clock):
    import time
    delay=at-clock()
    check(delay<=2)
    if delay>0:time.sleep(delay)
    fresh(at,clock())


def admitted(at,wire,ack,clock):
    """Release only at the local clock barrier. Raw arrival times are retained."""
    if at<=wire:return wire
    check(ack is not None and 0<ack[0]-ack[1] and at-wire<=2)
    if len(ack)==7:wait_local(at,clock)
    else:
        check(ack[0]-ack[1]<=.100 and at-wire<=.100)
        k.validate_ack(at,wire,clock)
    ready=clock()
    fresh(at,ready)
    return ready


def timing(at,wire,ready,ack,sent):
    limit=bound(ack,sent) if ack is not None else .100
    check(sent<=wire<=ready and at<=ready)
    if wire!=ready:
        check(ack is not None and 0<ack[0]-ack[1]<=limit and 0<at-wire<=limit)
    if ack is not None:
        check(sent<=ack[0] and sent<=ack[1] and ack[0]-ack[1]<=limit)


class Stream:
    def __init__(self,seed,sent,wire,ack):
        check(type(sent) in (float,int) and math.isfinite(sent) and 0<=sent<=seed["received"])
        k.checked_proof(seed,IDENTITY,seed["received"])
        timing(k.instant(seed["timestamp"]),wire,seed["received"],ack,sent)
        self.sent=sent
        self.ack=ack
        self.wire=wire
        self.after=max(sent,ack[0]) if ack is not None and ack[0]>ack[1] else sent
        self.seed=self.book=seed
        self.events=[]

    def push(self,event):
        check(len(self.events)<MAX_EVENTS)
        check(self.book["received"]<=event["wire"])
        timing(k.instant(event["timestamp"]),event["wire"],event["received"],self.ack,self.sent)
        self.book=apply(self.book,event)
        self.events.append(event)

    def ready(self):
        return k.instant(self.book["timestamp"])>self.after

    def proof(self):
        check(self.ready() and (self.events or self.wire!=self.seed["received"] or (self.ack and len(self.ack)==7)))
        return dict(source=SOURCE,seed=self.seed,events=self.events,sent=self.sent,wire=self.wire,ack=self.ack)


def replay(proof,ident,measured):
    check(ident==IDENTITY and proof["source"]==SOURCE and type(proof["events"]) is list
          and 0<=len(proof["events"])<=MAX_EVENTS)
    s=Stream(proof["seed"],proof["sent"],proof["wire"],proof["ack"])
    check(proof["events"] or s.wire!=s.seed["received"] or (s.ack and len(s.ack)==7))
    for event in proof["events"]:
        check(not s.ready())
        s.push(event)
    check(s.ready() and s.book["received"]==measured)
    return k.checked_proof(s.book,ident,measured)


def answer(s,r,source):
    check((r["venue"],r["market_key"],r["base"],r["quote"])==IDENTITY)
    m=s.book
    stamp=m["received"]
    at=str(k.instant(m["timestamp"]))
    q=dict(ask=m["asks"][0][0],ask_size=m["asks"][0][1],bid=m["bids"][0][0],
           bid_size=m["bids"][0][1],bid_at=at,ask_at=at,received_at=str(stamp),
           l2_proof=s.proof())
    replay(q["l2_proof"],IDENTITY,stamp)
    rules=dict(step=r["quantity_step"],min_notional=r["min_quote"],min_quantity=r["min_quantity"])
    return KEY,"USD","USDT",q,rules,stamp,source
