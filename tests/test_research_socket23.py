import json
from unittest.mock import patch
from collections import deque
import pytest
from learning import research_socket23 as session, shadow_books as book
from tests.test_shadow_books import ROW,fake
from paper_trading.native_currency import NativeInputError


class Socket:
    def __init__(self,fail=None):
        self.fail=fail
        self.log=[]
        self.q=deque()
        self.closed=False

    def send(self,x):
        a=json.loads(x)
        self.log.append(a["req_id"])
        if a["method"]=="unsubscribe":
            b=dict(method="unsubscribe",success=True,req_id=a["req_id"],
                   result=dict(channel="book",symbol="X/USD",depth=10))
            if self.fail=="detach":b["success"]=False
            if self.fail=="symbol":b["result"]["symbol"]="Y/USD"
            if self.fail=="tag":b["req_id"]-=1
            self.q.append(json.dumps(b))
            return
        f=fake(12908,broken=self.fail=="crc")
        r=json.loads(f.recv(1))
        r["req_id"]=a["req_id"]-int(self.fail=="ack")
        self.q.append(json.dumps(r))
        self.q.append(f.recv(1))

    def recv(self,timeout):
        if not self.q:raise TimeoutError
        return self.q.popleft()

    def close(self):
        self.closed=True


def fetch(s,cut=12907):
    t=iter([cut,12908,12908,12908,12908])
    return s.fetch(book.batch_rows([ROW]),lambda *args,**kw:book.receive(*args,clock=lambda:next(t),**kw))


def test_serial_reuse_and_limit(monkeypatch):
    s=session.Session()
    ws=Socket()
    with patch.object(session,"_open",return_value=ws) as connect:
        assert len(fetch(s))==1
        # An old snapshot cannot be a new opening even with a fresh tag.
        assert not fetch(s,12907.8)
        with pytest.raises(ValueError,match="snapshot_rate"):fetch(s)
        assert ws.log==[152,153,154,155] and connect.call_count==1
        assert s.stats["opened"]==1 and s.stats["reused"]==1
        s.close()
        assert ws.closed


@pytest.mark.parametrize("why",["detach","tag","symbol"])
def test_uncertain_cleanup_discards(why):
    ws=Socket(why)
    s=session.Session()
    with patch.object(session,"_open",return_value=ws) as c:
        with pytest.raises(OSError):fetch(s)
        assert ws.closed and s.ws is None
        with pytest.raises(ValueError,match="snapshot_rate"):fetch(s)
        assert c.call_count==1


@pytest.mark.parametrize("why",["crc","ack"])
def test_no_unproven_results(why):
    s=session.Session()
    with patch.object(session,"_open",return_value=Socket(why)):
        assert not fetch(s)
        s.close()


def test_global_backpressure_stays_authoritative():
    s=session.Session()
    with patch.object(session.snapshot,"_reserve",side_effect=NativeInputError("snapshot_rate_limit")) as gate:
        with pytest.raises(NativeInputError):fetch(s)
        assert gate.call_args.kwargs=={"shadow":True}
    assert s.ws is None and s.stats["opened"]==0


@pytest.mark.parametrize("fault",["wrong_tag","wrong_method","correct","blocked","idle"])
def test_heartbeat(fault):
    s=session.Session()
    class Fake:
        closed=False
        def send(self,msg):
            self.q=deque([json.dumps(dict(channel="heartbeat")),json.dumps(dict(
              method="pong" if fault!="wrong_method" else "other",
              req_id=json.loads(msg)["req_id"]+int(fault=="wrong_tag")))])
        def recv(self,timeout):
            if not self.q:raise TimeoutError
            return self.q.popleft()
        def close(self):self.closed=True
    ws=s.ws=Fake()
    s.last_use=session.time.monotonic()-(181 if fault=="idle" else 1)
    if fault=="blocked":
        with s.lock:s.heartbeat()
        assert not ws.closed and not hasattr(ws,"q")
    else:
        s.heartbeat()
        assert ws.closed==(fault!="correct")
        assert s.stats["pongs"]==int(fault=="correct")
        assert s.stats["heartbeat_errors"]==int(fault.startswith("wrong"))
    s.close()
    with pytest.raises(OSError):fetch(s)


def test_no_unbounded_wait():
    s=session.Session()
    with s.lock,patch.object(session,"_open") as c:
        with pytest.raises(ValueError,match="snapshot_rate"):fetch(s)
        assert not c.called
