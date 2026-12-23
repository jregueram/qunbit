import json,threading
from collections import deque
from datetime import datetime,timezone
from types import SimpleNamespace
from copy import deepcopy
import pytest
from learning import fxbook25 as fx,shadow_books as b,share24,selection21
from tests.test_shadow_books import ROW
from paper_trading import kraken_snapshot97 as k

R=dict(ROW,market_key=fx.KEY,market_id="USDTZUSD",base="USDT")
TABLE=b.batch_rows([R])


def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()


def msg(kind,t,ask,bid,crc=None):
    def make(rows):return [dict(price=x,qty=y) for x,y in rows]
    return dict(channel="book",type=kind,data=[dict(symbol=fx.PAIR,timestamp=stamp(t),
             asks=make(ask),bids=make(bid),checksum=k.checksum(ask,bid) if crc is None else crc)])


def sequence():
    ack=dict(method="subscribe",req_id=152,success=True,result=dict(channel="book",depth=10,symbol=fx.PAIR),time_out=stamp(100.05))
    s=msg("snapshot",99,[[11,5],[12,6]],[[10,7],[9,1]])
    first=msg("update",99.8,[[11,0]],[],k.checksum([[12,6]],[[10,7],[9,1]]))
    final=msg("update",100.1,[[12,4],[12,3]],[[10,8]],k.checksum([[12,3]],[[10,8],[9,1]]))
    return [ack,s,first,final]


def fetch(rows):
    q=deque(rows)
    def recv(timeout):
        if not q:raise TimeoutError
        return json.dumps(q.popleft())
    times=iter([100]+[100.2+x*.05 for x in range(len(rows))])
    return b.receive(SimpleNamespace(send=lambda x:None,recv=recv),TABLE,lambda:next(times),req_id=152)


def prove(answer):
    key,ccy,base,q,_,received,_=answer
    b.verify(dict(market=key,currency=ccy,base=base),q,received)
    selection21.fresh(q,100,101)
    return q


def test_observed_after_request():
    item,=fetch(sequence())
    q=prove(item)
    assert q["ask"]=="12" and q["ask_size"]=="3" and q["bid_size"]=="8"
    assert float(q["bid_at"])==float(q["ask_at"])==100.1
    assert q["l2_proof"]["source"]==fx.SOURCE and len(q["l2_proof"]["events"])==2
    with pytest.raises(ValueError):selection21.fresh(q,100.1,101)
    with pytest.raises(ValueError):selection21.fresh(q,100,130.1)


@pytest.mark.parametrize("fault",["no_ack","old_ack","no_seed","old_only","future","clock","seed_crc","delta_crc",
                                  "wrong","negative","crossed","empty","duplicate","zero","wrong_ack","time_missing"])
def test_no_synthetic_or_corrupt_quote(fault):
    a,s,x,y=sequence()
    rows=[a,s,x,y]
    if fault=="no_ack":rows=rows[1:]
    if fault=="old_ack":a["time_out"]=stamp(99)
    if fault=="wrong_ack":a["req_id"]=123
    if fault=="no_seed":rows=[a,x,y]
    if fault=="old_only":rows=rows[:-1]
    if fault=="future":y["data"][0]["timestamp"]=stamp(110)
    if fault=="clock":x["data"][0]["timestamp"]=stamp(98)
    if fault=="seed_crc":s["data"][0]["checksum"]+=1
    if fault=="delta_crc":x["data"][0]["checksum"]+=1
    if fault=="wrong":y["data"][0]["symbol"]="BTC/USD"
    if fault=="negative":y["data"][0]["asks"][0]["qty"]=-1
    if fault=="crossed":rows[-1]=msg("update",100.1,[],[[13,8]],k.checksum([[12,6]],[[13,8],[10,7],[9,1]]))
    if fault=="empty":rows[-1]=msg("update",100.1,[],[],k.checksum([[12,6]],[[10,7],[9,1]]))
    if fault=="duplicate":rows.insert(2,s)
    if fault=="zero":rows[-1]=msg("update",100.1,[[12,0]],[],0)
    if fault=="time_missing":y["data"][0].pop("timestamp")
    assert not fetch(rows)


def test_unmodified_snapshot_and_truncation():
    a,s,*_=sequence()
    s["data"][0]["timestamp"]=stamp(100.1)
    assert prove(fetch([s,a])[0])["l2_proof"]["source"]==k.SOURCE
    asks=[[p,2] for p in range(13,23)]
    bids=[[p,3] for p in range(10,0,-1)]
    seed=msg("snapshot",99,asks,bids)
    y=msg("update",100.1,[[12,5]],[],k.checksum([[12,5]]+asks[:-1],bids))
    y["data"][0].pop("bids")
    assert prove(fetch([a,seed,y])[0])["ask"]=="12"


@pytest.mark.parametrize("fault",["price","chain","crc","stamp","sent"])
def test_unbound_replay(fault):
    item=deepcopy(fetch(sequence())[0])
    q=item[3];p=q["l2_proof"]
    if fault=="price":q["bid_size"]="4"
    if fault=="chain":p["events"].pop(0)
    if fault=="crc":p["events"][-1]["checksum"]+=1
    if fault=="stamp":q["ask_at"]="100.05"
    if fault=="sent":p["sent"]=100.15
    with pytest.raises(ValueError):prove(item)


@pytest.mark.parametrize("arrival,ack_wire,closes,accepted",[
    (100.10,100.01,True,True),(100.00,100.01,True,False),
    (100.10,100.08,True,False),(100.10,100.01,False,False)])
def test_confirmed_clock_difference(monkeypatch,arrival,ack_wire,closes,accepted):
    ack,seed,x,y=sequence()
    ack["time_out"]=stamp(100.07)
    y["data"][0]["timestamp"]=stamp(100.16)
    msgs=deque([ack,seed,x,y])
    times=deque([100,ack_wire,100.07,100.07,100.08,100.09,arrival]+[100.161 if closes else arrival]*4)
    def recv(timeout):
        if not msgs:raise TimeoutError
        return json.dumps(msgs.popleft())
    monkeypatch.setattr(k.time,"sleep",lambda d:None)
    result=b.receive(SimpleNamespace(send=lambda x:None,recv=recv),TABLE,lambda:times.popleft(),req_id=152)
    assert bool(result)==accepted
    if not accepted:return
    q=prove(result[0])
    assert float(q["bid_at"])==100.16 and float(q["received_at"])>=100.16
    ev=q["l2_proof"]["events"][-1]
    assert ev["wire"]==arrival and ev["received"]>=100.16
    ev["wire"]=100.02
    with pytest.raises(ValueError):prove(result[0])


def test_subscription_metrics():
    s=share24.Shared()
    s.reset([threading.current_thread()])
    s.fetch(TABLE,lambda _:fetch(sequence()))
    s.fetch(TABLE,lambda _:[])
    def fail(_):raise ValueError("snapshot_rate_limit")
    with pytest.raises(ValueError):s.fetch(TABLE,fail)
    assert s.counts["fx_updates"]==s.counts["fx_absent"]==s.counts["fx_deferred"]==s.counts["fx_returned"]==1
    assert s.counts["fx_calls"]==3
