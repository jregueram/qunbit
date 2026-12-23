"""Small, sparse Kraken book batches for expiring research cases. Never emits signals."""
import json
from decimal import Decimal as D
import time

from learning.hybrid_tournament_v93 import quote
from learning import fxbook25 as fx
from paper_trading import kraken_snapshot97 as snapshot

SOURCE="paired15_ws_v2_ten_levels"
LIMIT=20


def catalog(row):
    return (row.get("venue")=="kraken" and row.get("quote") in ("USD","USDT")
        and row.get("market_key")=="kraken:"+row.get("market_id","")
        and row.get("manual_available") is True and all(row.get(k) for k in
        ("base","quantity_step","min_quantity","min_quote")))


def batch_rows(rows):
    if not 1<=len(rows)<=LIMIT or not all(catalog(r) for r in rows):raise ValueError("invalid_catalog")
    table={snapshot.symbol_for(row):row for row in rows}
    if len(table)!=len(rows):raise ValueError("symbol_collision")
    return table


def probe_clock(ws,req_id,clock):
    start=clock()
    tag=req_id+100000000
    ws.send(json.dumps(dict(method="ping",req_id=tag)))
    until=time.monotonic()+.25
    for _ in range(16):
        left=until-time.monotonic()
        if left<=0:break
        try:msg=json.loads(ws.recv(timeout=left))
        except TimeoutError:break
        end=clock()
        if msg.get("method")=="pong" and msg.get("req_id")==tag:
            try:return [start,end,snapshot.instant(msg["time_in"]),snapshot.instant(msg["time_out"])]
            except (KeyError,TypeError,ValueError):break
    return None


def receive(ws,table,clock=time.time,*,req_id=151,probe=False):
    """Only expose an acknowledged snapshot. Timestamps, depth, symbol and CRC all matter."""
    tick=time.monotonic()
    proof=probe_clock(ws,req_id,clock) if probe and fx.PAIR in table else None
    sent=clock()
    ws.send(json.dumps(dict(method="subscribe",req_id=req_id,params=dict(
        channel="book",symbol=list(table),depth=10,snapshot=True))))
    deadline=tick+4
    receive_until=deadline
    ack=set()
    books={}
    stream=fx_ack=None
    watch=bool(req_id!=151 and fx.PAIR in table and table[fx.PAIR]["market_key"]==fx.KEY)
    invalid=False
    for _ in range(512 if watch else 160):
        left=receive_until-time.monotonic()
        if left<=0:break
        try:data=json.loads(ws.recv(timeout=left),parse_float=D,parse_int=D)
        except TimeoutError:break
        stamp=clock()
        if data.get("method")=="subscribe" and data.get("req_id")==req_id:
            res=data.get("result") or {}
            symbol=res.get("symbol")
            if (data.get("success") is True and symbol in table and res.get("channel")=="book"
                    and res.get("depth")==10):
                try:
                    ack_time=snapshot.instant(data.get("time_out"))
                    if req_id!=151 and ack_time<sent:continue
                    evidence=[ack_time,stamp]
                    if watch and symbol==fx.PAIR and ack_time-stamp>.100 and proof:
                        evidence.extend([*proof,snapshot.instant(data.get("time_in"))])
                        fx.bound(evidence,sent)
                        fx.wait_local(ack_time,clock)
                    else:
                        snapshot.validate_ack(ack_time,stamp,clock)
                except (ValueError,TypeError,OverflowError):
                    # An invalid control frame cannot sign a book. Still
                    # require a clean unsubscribe before reusing the socket.
                    continue
                ack.add(symbol)
                if watch and symbol==fx.PAIR:fx_ack=evidence
        elif data.get("channel")=="book" and data.get("type")=="snapshot":
            content=data.get("data")
            if not isinstance(content,list) or len(content)!=1:continue
            symbol=content[0].get("symbol")
            if symbol not in table:continue
            if symbol in books:
                if watch and symbol==fx.PAIR:invalid=True
                continue
            try:
                wire=stamp
                if watch and symbol==fx.PAIR:
                    stamp=fx.admitted(snapshot.instant(content[0]["timestamp"]),wire,fx_ack,clock)
                books[symbol]=snapshot.from_message(table[symbol],data,stamp).validate(stamp)
                if watch and symbol==fx.PAIR:stream=fx.Stream(books[symbol].proof,sent,wire,fx_ack)
            except (ValueError,KeyError,ArithmeticError,TypeError):
                if watch and symbol==fx.PAIR:invalid=True
                continue
        elif watch and data.get("channel")=="book" and data.get("type")=="update":
            content=data.get("data")
            if not isinstance(content,list) or len(content)!=1 or not isinstance(content[0],dict):
                invalid=True
            elif content[0].get("symbol")==fx.PAIR and not invalid:
                if stream is None:
                    invalid=True
                elif not stream.ready():
                    try:
                        at=snapshot.instant(content[0]["timestamp"])
                        event=fx.parse(content[0],fx.admitted(at,stamp,stream.ack,clock))
                        stream.push(dict(event,wire=stamp))
                    except (ValueError,KeyError,ArithmeticError,TypeError,OverflowError):
                        invalid=True
        if watch and fx_ack and stream and stream.ready() and not invalid:
            if len(fx_ack)==7:break
            if probe and len(table)>1:
                # The FX snapshot has its own ACK and verified sequence. Give
                # coalesced secondary symbols one short, non-renewable grace
                # period. Keep the original four-second hard limit below.
                now=time.monotonic()
                if deadline-now<.20:break
                receive_until=min(receive_until,now+.15)
        if len(ack)==len(table)==len(books):
            if not watch or invalid or (stream is not None and stream.ready()):break
    answers=[]
    for symbol,r in table.items():
        if symbol not in ack or symbol not in books:continue
        if watch and symbol==fx.PAIR:
            if invalid or stream is None or not stream.ready() or (fx_ack and fx_ack[0]>fx_ack[1] and stream.ack!=fx_ack):continue
            if stream.book["received"]-sent>4 or (probe and time.monotonic()>deadline):continue
            if stream.events or stream.wire!=stream.seed["received"] or (fx_ack and len(fx_ack)==7):
                answers.append(fx.answer(stream,r,SOURCE))
                continue
        book=books[symbol]
        if fx_ack and len(fx_ack)==7 and snapshot.instant(book.proof["timestamp"])<=fx_ack[0]:continue
        q=quote(book.top(book.received),book.received)
        if req_id!=151 and min(float(q["bid_at"]),float(q["ask_at"]))<=sent:continue
        q["l2_proof"]=book.proof
        answers.append((book.market,book.currency,book.base,q,
                        dict(step=r["quantity_step"],min_notional=r["min_quote"],min_quantity=r["min_quantity"]),
                        book.received,SOURCE))
    return answers


def fetch(rows):
    from learning.research_socket23 import SESSION
    from learning.share24 import SHARED
    from functools import partial
    return SHARED.fetch(batch_rows(rows),lambda table:SESSION.fetch(table,partial(receive,probe=True)))


def verify(entry,q,measured):
    # Replayed during archival, ablation and economic reporting as well as capture.
    if not entry["market"].startswith("kraken:"):raise ValueError("wrong_venue")
    ident=("kraken",entry["market"],entry["base"],entry["currency"])
    proof=q["l2_proof"]
    if proof.get("source")==fx.SOURCE:
        at,received,asks,bids=fx.replay(proof,ident,measured)
    else:
        at,received,asks,bids=snapshot.checked_proof(proof,ident,measured)
    if not (float(q["received_at"])==received==measured and float(q["bid_at"])==float(q["ask_at"])==at
            and [D(q["bid"]),D(q["bid_size"])]==list(map(D,bids[0]))
            and [D(q["ask"]),D(q["ask_size"])]==list(map(D,asks[0]))):
        raise ValueError("unbound_book")


def due(db,universe,now,lag):
    rows=db.execute("""SELECT market,currency FROM paired15 WHERE measured IS NULL
              AND market LIKE 'kraken:%' AND due BETWEEN ? AND ? ORDER BY due,rowid LIMIT 60""",
              (now-lag+7,now-5)).fetchall()
    pending={}
    for key,ccy in rows:
        r=universe.native_reference(key,now)
        if r and r.get("market_key")==key and r.get("quote")==ccy and catalog(r):
            pending.setdefault(snapshot.symbol_for(r),dict(r))
        if len(pending)>=LIMIT:break
    return list(pending.values())

