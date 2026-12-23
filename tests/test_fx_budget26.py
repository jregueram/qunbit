from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch
import pytest
from paper_trading import kraken_snapshot97 as k
from learning import research_socket23 as socket
from tests.test_research_socket23 import Socket,fetch


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    for name in ("_recent","_entries"):
        monkeypatch.setattr(k,name,deque())


@pytest.mark.parametrize("used",range(9))
def test_recovery_is_bounded_by_engine_reserve(used):
    for _ in range(used):k._reserve(2)
    allowed=2 if used<2 else 1 if used<=5 else 0
    if used==1:allowed=1
    for _ in range(allowed):k._reserve(2,shadow=True)
    with pytest.raises(ValueError,match="snapshot_rate_limit"):k._reserve(2,shadow=True)
    for _ in range(8-allowed-used):k._reserve(2)
    assert len(k._recent)==8
    with pytest.raises(ValueError):k._reserve(62)
    k._reserve(62.01,shadow=True)
    assert len(k._recent)==1


def test_sleeping_session_recovers_while_engine_is_active():
    for t in [100,120,135]:k._reserve(t)
    k._reserve(140,shadow=True)
    for t in [150,160,170]:k._reserve(t)
    with pytest.raises(ValueError):k._reserve(200,shadow=True)
    k._reserve(201,shadow=True)
    assert sum(owner=="research" for t,owner in k._recent)==1


def test_entry_retries_cannot_expand():
    k._reserve(1,shadow=True)
    k._reserve(2)
    k._reserve(3)
    k._reserve(4,entry=True)
    with pytest.raises(ValueError):k._reserve(5,entry=True)
    with pytest.raises(ValueError):k._reserve(5,entry=True,shadow=True)


def test_recovery_race():
    for _ in range(3):k._reserve(22)
    def claim(_):
        try:k._reserve(23,shadow=True)
        except ValueError:return 0
        return 1
    with ThreadPoolExecutor(max_workers=4) as workers:
        assert sum(workers.map(claim,range(32)))==1
    for _ in range(4):k._reserve(24)


def test_isolate_bad_clock_but_require_detach():
    class BadClock(Socket):
        def send(self,x):
            super().send(x)
            if json.loads(x)["req_id"]==152:
                d=json.loads(self.q.popleft())
                d["time_out"]="2030-01-01T00:00:00Z"
                self.q.appendleft(json.dumps(d))
    s=socket.Session()
    ws=BadClock()
    with patch.object(socket,"_open",return_value=ws) as op:
        try:
            assert fetch(s)==[]
            assert len(fetch(s))==1 and op.call_count==1
            assert s.stats["detached"]==2
        finally:s.close()
