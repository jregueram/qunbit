"""Exercise the actual paper authorization and settlement backed by temporary SQLite."""
import pytest
import test_native_signal_pipeline88 as pipeline
from paper_trading.native_currency import NativeInputError
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority


@pytest.fixture
def paper():
    p = pipeline.Pipeline()
    p.setUp()
    try:
        yield p
    finally:
        p.doCleanups()


def buy(p,digest="c"*64):
    return p.e.quote(p.q,"buy","1",p.p,entry_digest=digest,**p.rules)


def test_same_signal_two_tickets_replay_restart_and_exit(paper):
    p=paper
    first,second=buy(p),buy(p)
    for request,t in (("request01",first),("request02",second)):
        assert p.a.authorize(request,t["ticket_id"],p.mean_signal(t,"0.10"))["grant"]
    def execute(request,t):
        return p.e.execute(request,t["ticket_id"],p.q,p.p,**p.rules)
    original=execute("request01",first)
    p.a=NativeRehearsalAuthority(p.path,account_scope="owner-test",clock=lambda:p.now)
    p.e=p.a.executor
    assert execute("request01",first)==original
    with pytest.raises(NativeInputError,match="native_entry_already_filled"):
        execute("request02",second)
    with pytest.raises(NativeInputError,match="native_entry_already_filled"):
        buy(p)
    assert p.e.verify()["fills"]==1
    assert buy(p,"d"*64)["ticket_id"]
    sell=p.quote("sell")
    assert p.a.authorize("request03",sell["ticket_id"],p.signal(sell))["grant"]
    assert execute("request03",sell)["fill"]["side"]=="sell"
    assert p.e.verify()["fills"]==2


def test_identity_and_no_fill_retry(paper):
    p=paper
    t=buy(p,"e"*64)
    with pytest.raises(NativeInputError,match="native_entry_digest_mismatch"):
        p.a.authorize("request04",t["ticket_id"],p.mean_signal(t,"0.1"))
    assert buy(p,"e"*64)["ticket_id"]
    with pytest.raises(NativeInputError,match="native_entry_digest_invalid"):
        buy(p,"")
    assert p.e.verify()["fills"]==0
