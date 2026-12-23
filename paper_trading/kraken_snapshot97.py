"""Public Kraken v2 L2 snapshot, validated at the actual exchange timestamp.

No credentials and no order endpoints. A complete ten-level snapshot is
independently checked before creating a native L2 observation.
"""
from datetime import datetime
from decimal import Decimal as D
from hashlib import sha256
import json,time,threading,zlib
from collections import deque
from paper_trading.native_currency import NativeInputError,decimal

SOURCE="kraken_public_ws_v2_snapshot"
_recent=deque()
_entries=deque()
_lock=threading.Lock()

def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def instant(value):
    try:
        dt=datetime.fromisoformat(value)
        require(dt.tzinfo is not None,"snapshot_timestamp")
        return dt.timestamp()
    except (ValueError,TypeError,AttributeError,OverflowError) as e:
        raise NativeInputError("snapshot_timestamp") from e

def symbol_for(row):
    # Kraken v2 names Bitcoin BTC, even where v1 wsname says XBT.
    base=row["base"];quote=row["quote"]
    if base=="XBT":base="BTC"
    return base+"/"+quote

def digits(value):
    return format(decimal(value,positive=True),"f").replace(".","").lstrip("0")

def checksum(asks,bids):
    # Exchange-defined order: asks ascending, then bids descending.
    message="".join(digits(p)+digits(q) for side in (asks,bids) for p,q in side)
    return zlib.crc32(message.encode("ascii")) & 0xffffffff

def checked_proof(proof,identity,now):
    from paper_trading.native_l2_depth88 import fresh
    v,m,b,c=identity
    require(v=="kraken" and proof.get("source")==SOURCE and proof.get("market")==m
            and proof.get("symbol")==symbol_for({"base":b,"quote":c}),"snapshot_identity")
    at=instant(proof.get("timestamp"));received=proof.get("received")
    fresh(received,now);fresh(at,received);fresh(at,now)
    a=proof.get("asks");d=proof.get("bids")
    for rows,reverse in ((a,False),(d,True)):
        require(isinstance(rows,list) and 1<=len(rows)<=10,"snapshot_depth")
        prices=[]
        for row in rows:
            require(isinstance(row,list) and len(row)==2 and all(isinstance(x,str) for x in row),"snapshot_encoding")
            prices.append(decimal(row[0],positive=True));decimal(row[1],positive=True)
        require(prices==sorted(set(prices),reverse=reverse),"snapshot_order")
    require(D(d[0][0])<=D(a[0][0]),"crossed_book")
    expected=proof.get("checksum")
    require(type(expected) is int and checksum(a,d)==expected,"snapshot_checksum")
    return at,received,a,d

def from_message(row,message,received):
    from paper_trading.native_l2_depth88 import L2,Level
    require(message.get("channel")=="book" and message.get("type")=="snapshot"
            and isinstance(message.get("data"),list) and len(message["data"])==1,"snapshot_message")
    x=message["data"][0]
    def levels(key):
        return [[format(decimal(v["price"],positive=True),"f"),format(decimal(v["qty"],positive=True),"f")] for v in x[key]]
    raw_crc=x.get("checksum")
    require(isinstance(raw_crc,(int,D)) and raw_crc==int(raw_crc),"snapshot_checksum")
    proof=dict(source=SOURCE,market=row["market_key"],symbol=x.get("symbol"),timestamp=x.get("timestamp"),
               received=received,checksum=int(raw_crc),asks=levels("asks"),bids=levels("bids"))
    identity=(row["venue"],row["market_key"],row["base"],row["quote"])
    at,received,a,d=checked_proof(proof,identity,received)
    return L2(*identity,received,tuple(Level(D(p),D(q),at) for p,q in d),
              tuple(Level(D(p),D(q),at) for p,q in a),proof)

def verify_depth(depth,now):
    from paper_trading.native_l2_depth88 import Level
    at,received,a,d=checked_proof(depth.proof,(depth.venue,depth.market,depth.base,depth.currency),now)
    require(depth.received==received
            and depth.bids==tuple(Level(D(p),D(q),at) for p,q in d)
            and depth.asks==tuple(Level(D(p),D(q),at) for p,q in a),"snapshot_level_mismatch")

def verify_terms(proof,identity,book,parts,side,now):
    at,received,a,d=checked_proof(proof,identity,now)
    require(book.received_at==received and book.bid_at==book.ask_at==at
            and book.bid==D(d[0][0]) and book.ask==D(a[0][0])
            and book.bid_size==D(d[0][1]) and book.ask_size==D(a[0][1]),"snapshot_book_mismatch")
    require(isinstance(parts,list) and parts,"snapshot_parts_missing")
    available={D(p):D(q) for p,q in (a if side=="buy" else d)}
    for item in parts:
        require(D(item["price"]) in available and available[D(item["price"])]==D(item["available"])
                and item["observed"]==at,"snapshot_part_mismatch")

_backoff={}


def fetch_snapshot(row,*,clock=time.time,entry=False):
    # One verified snapshot per connection. Never sleep on the order thread.
    key=row.get("market_key")
    with _lock:
        failures,until=_backoff.get(key,(0,0))
        require(time.monotonic()>=until,"snapshot_rate_limit")
    try:
        book=_snapshot(row,clock=clock,entry=True) if entry else _snapshot(row,clock=clock)
    except NativeInputError as exc:
        if exc.reason in ("snapshot_unavailable","snapshot_subscription","snapshot_checksum"):
            with _lock:
                _backoff[key]=(min(5,failures+1),time.monotonic()+min(30,2**failures))
        raise
    with _lock:
        _backoff.pop(key,None)
    return book


def validate_ack(stamp,received,clock):
    """The subscription ACK is control data. Never adjust book timestamps."""
    from paper_trading.native_l2_depth88 import fresh
    if 0<stamp-received<=.100:
        # Only the bounded public socket worker waits for clock convergence.
        delay=stamp-clock()
        if 0<delay<=.100:time.sleep(delay)
        fresh(stamp,clock())
    else:fresh(stamp,received)


def _reserve(now, *, entry=False, shadow=False):
    # One sliding budget. At most two research openings, leaving at least
    # six per minute for the engine. A full window of native quotes alone
    # must not be mistaken for a prior research connection.
    with _lock:
        def stamp(record):
            return record[0] if isinstance(record,tuple) else record
        while _recent and stamp(_recent[0])<now-60:_recent.popleft()
        while _entries and _entries[0]<now-60:_entries.popleft()
        require(len(_recent)<8,"snapshot_rate_limit")
        native=sum(isinstance(r,tuple) and r[1]=="native" for r in _recent)
        # Unclassified records consume both allowances conservatively.
        if shadow:
            require(not entry and len(_recent)-native<2,"snapshot_rate_limit")
            # Only one recovery slot on a busy station. Keep two immediately
            # available to priority requests even after this admission.
            if len(_recent)>=2:
                require(native==len(_recent) and native<=5,"snapshot_rate_limit")
        if entry:
            require(len(_entries)<2 and len(_recent)<4,"snapshot_rate_limit")
            _entries.append(now)
        _recent.append((now,"research" if shadow else "native"))


def _snapshot(row,*,clock,entry=False):
    require(row.get("venue")=="kraken" and row.get("market_key")=="kraken:"+row.get("market_id","")
            and row.get("manual_available") is True and row.get("quote") in ("USD","USDT","EUR"),"snapshot_catalog")
    from paper_trading.native_l2_depth88 import fresh
    from websockets.sync.client import connect
    symbol=symbol_for(row)
    # Bounded public connection rate, no unbounded reconnects.
    _reserve(clock(),entry=entry)
    try:
        with connect("wss://ws.kraken.com/v2",open_timeout=2 if entry else 4,close_timeout=1,max_size=262144) as ws:
            ws.send(json.dumps({"method":"subscribe","params":{"channel":"book","symbol":[symbol],"depth":10,"snapshot":True},"req_id":97}))
            deadline=time.monotonic()+(2 if entry else 5);ack=False;pending=None
            while time.monotonic()<deadline:
                raw=ws.recv(timeout=max(.05,deadline-time.monotonic()))
                received=clock()
                data=json.loads(raw,parse_float=D,parse_int=D)
                if data.get("method")=="subscribe" and data.get("req_id")==97:
                    result=data.get("result") or {}
                    require(data.get("success") is True and result.get("symbol")==symbol
                            and result.get("channel")=="book" and result.get("depth")==10,"snapshot_subscription")
                    validate_ack(instant(data.get("time_out")),received,clock);ack=True
                elif data.get("channel")=="book" and data.get("type")=="snapshot":
                    pending=from_message(row,data,received)
                if ack and pending:return pending.validate(clock())
    except NativeInputError:raise
    except Exception as e:raise NativeInputError("snapshot_unavailable") from e
    raise NativeInputError("snapshot_unavailable")
