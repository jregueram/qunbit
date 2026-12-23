import sqlite3
import threading
from collections import deque
from contextlib import closing, contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
from paper_trading.native_discovery import discover, cool_down
from paper_trading.native_currency import NativeInputError
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading import native_market_context as context
from paper_trading import kraken_snapshot97 as snapshot
from test_kraken_snapshot97 import ROW, message, NOW

def row(symbol="X", venue="mexc", **kw):
    quote = "USD" if venue=="kraken" else "USDT"
    return dict(dict(venue=venue, base=symbol, market_key=f"{venue}:{symbol}{quote}",
                market_id=f"{symbol}{quote}", quote=quote, manual_available=True,
                status="below_cost", expires_at=NOW+30, received_at=NOW-20,
                batch_model={"changes":[1,1,1,1,1,1,1,1]}, catalog_fee_bps=10,
                comparison_s=30, quote_volume_24h=125000, spread_bps=7,
                quantity_step="1",min_quantity="1",min_quote="1",ask=5,catalog_observed_at=NOW),**kw)

class Catalog:
    def __init__(self, products):
        self.by_key={r["market_key"]:r for r in products}
        self.lock=threading.Lock()
    def lookup(self,key,now):
        return self.by_key.get(key)
    def shortlist(self,now,limit,funded):
        return []
    def research_rotation(self,now,limit,funded):
        return [r for r in self.by_key.values() if (r["venue"],r["quote"]) in funded][:limit]

def test_direction_cost_age_and_cash():
    products=[row(),row("old",expires_at=NOW),row("down",batch_model={"changes":[-1]*8}),
        row("low",quote_volume_24h=1000),row("spike",batch_model={"changes":[0,0,0,20]}),
        row("poor",catalog_fee_bps=200),row("nan",spread_bps=float("nan")),
        row("rev",batch_model={"changes":[10,2,-1,-1,-1]}),row("skip"),
        row("disabled",manual_available=False),row("expensive"),row("cool"),
        row("seen"),row("cashless","gate")]
    out=discover(Catalog(products),NOW,{("mexc","USDT")},{"mexc:skipUSDT"},
        {"mexc:seenUSDT":NOW},{"mexc:coolUSDT":NOW+20},lambda r:r["base"]=="expensive",8)
    assert [r["base"] for r in out]==["X"] and out[0]["discovery_ratio"]>1
    assert "discovery_ratio" not in products[0]

def test_diversify_one_per_base_new_bar():
    now=int(NOW//300)*300+300
    markets=[dict(r,received_at=now-2,expires_at=now+15) for r in
             [row(),row("X","gate"),row("Y"),row("Z","kraken")]]
    out=discover(Catalog(markets),now,{("mexc","USDT"),("gate","USDT"),("kraken","USD")},
        set(),{"mexc:XUSDT":now-1},{},lambda r:False,2)
    assert [r["base"] for r in out]==["X","Y"]

def test_defer_repeated_missing_books_then_reset():
    failures={}
    stale={"status":"native_market_unavailable","reason":"native_stale"}
    assert [cool_down(failures,"x",t,stale) for t in (0,100,405,1400)]==[90,300,900,900]
    assert cool_down(failures,"x",5010,stale)==90
    assert cool_down(failures,"x",5110,{"status":"native_hold"})==0
    assert failures=={}

@contextmanager
def owner(tmp_path,positions=()):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE native_positions(venue,market,base,currency,units);
            CREATE TABLE native_cash(venue,currency,amount);
            INSERT INTO native_cash VALUES('kraken','USD','96.12');""")
        db.executemany("INSERT INTO native_positions VALUES(?,?,?,?,1)",positions)
        @contextmanager
        def tx(*,write=False):
            assert not write
            yield db
        plan={"cash_mode":"paper_usd_on_demand_139","risk":{},"fee_minima":{"USD":".05","USDT":".05"}}
        yield SimpleNamespace(executor=SimpleNamespace(transaction=tx,epoch=lambda db:("epoch",plan)),
            scope="owner",clock=lambda:NOW,operational=True,directory=tmp_path,epoch_sha="epoch")

def test_protect_held_deadlines_and_retries_before_discovery(tmp_path):
    rows=[row("H","kraken"),row("D"),row("R"),row("A"),row("B"),row("C","gate"),row("E","kraken"),
          row("F"),row("G","gate"),row("I","kraken")]
    strategy=object.__new__(UniverseStrategy)
    strategy.engine=SimpleNamespace(universe=Catalog(rows))
    strategy.native_focus=()
    strategy.native_focus_until=NOW+120
    strategy.native_retry={"mexc:RUSDT":NOW+60}
    strategy.native_cooldown={"kraken:HUSD":NOW+400,"mexc:DUSDT":NOW+300}
    strategy.native_last_evaluated={r["market_key"]:NOW for r in rows[:3]}
    with owner(tmp_path,[("kraken","kraken:HUSD","H","USD")]) as a, patch(
            "paper_trading.forward_capture.due_native_symbols",return_value=["mexc:DUSDT"]):
        batch=strategy.native_rows(a,NOW,limit=8)
    assert list(batch)[:3]==["kraken:HUSD","mexc:DUSDT","mexc:RUSDT"]
    assert len(batch)==8
    assert sum("discovery_ratio" in r for r in batch.values())==2
    assert {r["venue"] for r in batch.values()}=={"gate","mexc","kraken"}

def test_owner_wallet_excludes_new_eur_even_when_due_but_keeps_exits(tmp_path):
    assets=[row(k,"kraken",quote="EUR",market_id=k+"EUR",market_key="kraken:"+k+"EUR") for k in ("H","N")]
    strategy=object.__new__(UniverseStrategy)
    strategy.engine=SimpleNamespace(universe=Catalog(assets+[row("X","kraken"),row("S")]))
    strategy.native_focus=("kraken:NEUR",)
    strategy.native_focus_until=NOW+300
    strategy.native_retry={"kraken:NEUR":NOW+60}
    strategy.native_cooldown={}
    strategy.native_last_evaluated={}
    with owner(tmp_path,[("kraken","kraken:HEUR","H","EUR")]) as a, patch(
            "paper_trading.forward_capture.due_native_symbols",return_value=["kraken:NEUR"]):
        batch=strategy.native_rows(a,NOW,limit=8)
    assert list(batch)[0]=="kraken:HEUR"
    assert set(batch)=={"kraken:HEUR","kraken:XUSD","mexc:SUSDT"}


def test_discovery_never_consumes_exit_quota(monkeypatch):
    monkeypatch.setattr(snapshot,"_recent",deque())
    monkeypatch.setattr(snapshot,"_entries",deque())
    for t in [1,2]:
        snapshot._reserve(t,entry=True)
    with pytest.raises(NativeInputError,match="snapshot_rate_limit"):
        snapshot._reserve(3,entry=True)
    for t in range(3,9):
        snapshot._reserve(t)
    with pytest.raises(NativeInputError,match="snapshot_rate_limit"):
        snapshot._reserve(10)
    snapshot._reserve(100,entry=True)

@pytest.mark.parametrize("fault",[None,"snapshot_checksum","snapshot_rate_limit"])
def test_stale_entry_only_fresh_verified_retry(tmp_path,monkeypatch,fault):
    r=row("X","kraken")
    book=snapshot.from_message(ROW,message(),NOW)
    rest=Mock(side_effect=[NativeInputError("native_stale"),book])
    retry=Mock(return_value=book,side_effect=NativeInputError(fault) if fault else None)
    monkeypatch.setattr(context,"fetch_l2",rest)
    monkeypatch.setattr(snapshot,"fetch_snapshot",retry)
    with owner(tmp_path) as a:
        if fault=="snapshot_checksum":
            with pytest.raises(NativeInputError,match=fault):
                context.market_context(a,Catalog([r]),r,fetch=rest)
        else:
            assert context.market_context(a,Catalog([r]),r,fetch=rest)[1] is book
        retry.assert_called_once_with(r,clock=a.clock,entry=True)
        assert rest.call_count==(2 if fault=="snapshot_rate_limit" else 1)

def test_no_discovery_socket_when_invested(tmp_path,monkeypatch):
    r=row("X","kraken")
    h=row("H","kraken")
    from dataclasses import replace
    def fetch(r,clock):
        if r["base"]=="H":
            return replace(snapshot.from_message(ROW,message(),NOW),market=h["market_key"],base="H",proof=None)
        raise NativeInputError("native_stale")
    monkeypatch.setattr(context,"fetch_l2",fetch)
    with owner(tmp_path,[("kraken","kraken:HUSD","H","USD")]) as a, patch.object(snapshot,"fetch_snapshot") as ws:
        with pytest.raises(NativeInputError,match="native_stale"):
            context.market_context(a,Catalog([r,h]),r,fetch=fetch)
        ws.assert_not_called()
