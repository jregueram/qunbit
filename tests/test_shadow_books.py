from collections import deque
from contextlib import closing
from datetime import datetime,timezone
from types import SimpleNamespace
from unittest.mock import patch
import json
import pytest
from learning import paired15,shadow_books as books
from learning.timed_probes import observe
from learning.hybrid_tournament_v93 import Tournament
from scripts.paired_archive import read_cases,replay
from tests.test_paired15 import snapshot
from paper_trading import kraken_snapshot97 as k

ROW=dict(venue="kraken",base="X",quote="USD",market_key="kraken:XUSD",market_id="XUSD",manual_available=True,
         min_quote="1",min_quantity=".001",quantity_step=".001")


def fake(at,ack=True,broken=False,symbol="X/USD"):
    now=datetime.fromtimestamp(at-.3,timezone.utc).isoformat()
    messages=deque()
    if ack:messages.append(dict(method="subscribe",req_id=151,success=True,result=dict(depth=10,channel="book",symbol=symbol),time_out=now))
    checksum=k.checksum([["11","2"]],[["10","3"]])
    messages.append(dict(channel="book",type="snapshot",data=[dict(symbol=symbol,timestamp=now,
         checksum=checksum+int(broken),asks=[dict(price=11,qty=2)],bids=[dict(price=10,qty=3)])]))
    def recv(timeout):
        if not messages:raise TimeoutError
        return json.dumps(messages.popleft())
    return SimpleNamespace(send=lambda x:None,recv=recv)


def test_batch_replay_and_time_window(tmp_path):
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot())
        catalog=SimpleNamespace(native_reference=lambda m,t:ROW)
        assert books.due(db,catalog,12901,120)==[]
        table=books.batch_rows(books.due(db,catalog,12908,120))
        args=books.receive(fake(12908),table,lambda:12908)
        paired15.mark(db,*args[0])
        assert db.execute("SELECT measured FROM paired15").fetchone()==(12908,)
        paired15.mark(db,*args[0])
    case=next(read_cases(tmp_path,10000,13000))
    assert replay(case,10000,13000)
    q=case["outcome"]["quote"]
    q["bid"]="11"
    with pytest.raises(ValueError,match="unbound_book"):books.verify(case["entry"],q,12908)


def test_ack_identity_integrity_and_limits():
    table=books.batch_rows([ROW])
    for ws in (fake(12908,ack=False),fake(12908,broken=True),fake(12908,symbol="Y/USD")):
        assert books.receive(ws,table,lambda:12908)==[]
    with pytest.raises(ValueError):books.batch_rows([ROW,ROW])
    with pytest.raises(ValueError):books.batch_rows([dict(ROW,manual_available=False)])
    with pytest.raises(ValueError):books.batch_rows([dict(ROW,quote="EUR")])
    with patch.object(k,"_recent",deque([100.,110.])),patch.object(k,"_entries",deque()):
        with pytest.raises(ValueError,match="snapshot_rate_limit"):k._reserve(120.,shadow=True)
        k._reserve(120.,entry=True)
        k._reserve(121.,entry=True)
        assert len(k._entries)==2


def test_batch_backpressure_and_owner_priority(tmp_path):
    from concurrent.futures import Future
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot())
        c=paired15.Collector(SimpleNamespace(native_reference=lambda key,t:ROW))
        done=Future()
        done.set_result(books.receive(fake(12910),books.batch_rows([ROW]),lambda:12910))
        try:
            with patch.object(c.pool,"submit",return_value=done) as call:
                c.tick(db,12908)
                c.tick(db,12911)
                assert call.call_count==1
                assert db.execute("SELECT measured FROM paired15").fetchone()==(12910,)
                assert c.next_snapshot>=12908+60
        finally:c.close()

