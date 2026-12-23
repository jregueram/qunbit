from contextlib import closing
from decimal import Decimal as D
import pytest
from test_native_economics import db, book, NativeScanTerms, POLICY, T, rules
from test_paired15 import snapshot, mark, observe, Tournament
from paper_trading.entry_guard19 import check, prior_noise
from learning import paired15
from learning.entry_challenges19 import freeze

BARS = [(T-(31-i)*300,10,T-(31-i)*300) for i in range(32)]


def probe(db, mean=".05", many=True):
    q, depth = book(many=many)
    terms = NativeScanTerms(db,q,depth,cash=11,equity=11,held=0,policy=POLICY,rules=rules("1"),
                            now=T,side="buy",stress_fraction=.001,protect_entry=True,on_demand=True)
    return terms.entry_diagnostics(1,D(mean))


@pytest.mark.parametrize("spent,blocked", [("0",False),("4",False),("4.1",True),("5",True)])
def test_net_available_at_bid(db,spent,blocked):
    db.execute("insert into native_depth_usage values('kraken','kraken:XUSD','sell','9.99',?,?)",(spent,T))
    before=db.total_changes
    guard=check(probe(db),BARS,D(1),"USD",T)
    assert guard["reason"] == ("entry_thin_bid" if blocked else None)
    assert not guard["execution_authority"]
    assert db.total_changes == before


def test_exact_top_not_promoted(db):
    study=probe(db,many=False)
    assert study["status"]=="top_only"
    assert check(study,BARS,D(1),"USD",T)["reason"] is None


def test_stress_and_noise(db):
    assert check(probe(db,".02"),BARS,D(1),"USD",T)["reason"]=="entry_stressed_cost"
    noisy=BARS[:-2]+[(T-300,11,T-300),BARS[-1]]
    assert check(probe(db),noisy,D(1),"USD",T)["reason"]=="entry_noise_stop"
    assert prior_noise(noisy)[0]==prior_noise(noisy[:-1]+[(T,20,T)])[0]


@pytest.mark.parametrize("change", [dict(status="missing_fx"),dict(quantity="2"),dict(currency="USDT"),
                                     dict(at=T-2),dict(stressed_net_margin_fraction=".99"),
                                     dict(remaining_return="NaN"),dict(best_bid_unspent="Infinity")])
def test_invalid_abstains(db,change):
    assert check(dict(probe(db),**change),BARS,D(1),"USD",T)["reason"]=="entry_guard_unverified"


def test_paired_study_freezes_before_label(tmp_path):
    t=Tournament(tmp_path)
    with closing(t.connect()) as cx,cx:
        observe(cx,snapshot())
        blob,sha=cx.execute("select entry,commitment from paired15").fetchone()
        entry=paired15.unpack(blob,sha)
        assert entry["challenges"]==freeze(entry)
        assert entry["challenges"]["votes"]["breakout"]
        assert not freeze(dict(entry,quote=dict(entry["quote"],bid_size="1")))["votes"]["liquid"]
        mark(cx)
        assert cx.execute("select commitment from paired15").fetchone()[0]==sha
    def summary(at):
        return paired15.report(tmp_path,at)["challenges"]
    assert not summary(13019)["lanes"]
    lane=summary(13020)["lanes"]["USD"]
    assert lane["priced"]==1 and lane["models"]["cash"]["net"]==0
    assert lane["models"]["breakout"]["net"]>0
    with closing(t.connect()) as cx,cx:
        cx.execute("update paired15 set digest='invalid'")
    assert summary(13020)["invalid"]==1 and summary(13020)["lanes"]["USD"]["priced"]==0
