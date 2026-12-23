from decimal import Decimal as D
from contextlib import closing
from datetime import datetime,timezone
from unittest.mock import patch,Mock
from pathlib import Path
import sqlite3,time,json
import pytest
from paper_trading.native_currency import NativeInputError
from paper_trading.native_market_context import market_context,portfolio_context
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_operational_risk import buy_veto
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from test_native_epoch_rehearsal88 import fixture
from scripts import native_owner_cutover as cutover
from paper_trading import native_owner_activation as activation

class Catalog:
    def __init__(self,row):self.row=row
    def lookup(self,key,now):
        if key==self.row["market_key"]:return dict(self.row,manual_available=False,status="stale")
    def native_reference(self,key,now):
        if key==self.row["market_key"]:return self.row

def make_authority(tmp_path,monkeypatch):
    folder=tmp_path/"data/qunbit-v02";path=folder/"paper_v2.sqlite3"
    fixture(path);monkeypatch.setattr(activation,"ROOT",tmp_path);monkeypatch.setattr(cutover,"ROOT",tmp_path)
    cutover.migrate(path,fresh_start=True)
    return NativeRehearsalAuthority(path,account_scope="owner",clock=time.time)

def test_partial_portfolio_preserves_inventory_and_recovers(tmp_path,monkeypatch):
    from paper_trading.native_cash_allocation95 import allocate,CROSS
    from paper_trading.native_currency import NativeQuote
    from paper_trading.v2_market import Book
    a=make_authority(tmp_path,monkeypatch);now=time.time()
    q=NativeQuote(*CROSS,Book(D(".999"),D("1.001"),D(1000),D(1000),now,now,now))
    allocate(a.executor,q,{"lot_step":".00000001","min_quantity":"5","min_notional":".5"})
    row=dict(venue="kraken",market_key=CROSS[1],market_id="USDTZUSD",base="USDT",quote="USD",manual_available=True,
        catalog_observed_at=time.time(),quantity_step=".00000001",min_quantity="5",min_quote=".5")
    cat=Catalog(row)
    attempts=[]
    def unavailable(r,*,clock):
        attempts.append(r["market_key"]);raise NativeInputError("native_stale")
    marks,fx,depth=portfolio_context(a,cat,fetch=unavailable,partial=True)
    assert attempts==[CROSS[1],CROSS[1]] and not marks and fx is None and not depth
    p=a.portfolio_view(account_scope="owner",marks=marks,usdt_usd=fx)
    assert not p["valuation_fresh"] and p["equity_usd"] is None
    assert len(p["balances"])==3 and p["known_subtotal_usd"]=="40.00"
    with pytest.raises(NativeInputError):portfolio_context(a,cat,fetch=unavailable)
    def fresh(r,*,clock):
        t=clock()
        return L2(r["venue"],r["market_key"],r["base"],r["quote"],t,
            (Level(D(".999"),D(1000),t),),(Level(D("1.001"),D(1000),t),))
    marks,fx,depth=portfolio_context(a,cat,fetch=fresh,partial=True)
    assert fx and a.portfolio_view(account_scope="owner",marks=marks,usdt_usd=fx)["valuation_fresh"]
    assert a.executor.verify()["fills"]==0 and a.executor.verify()["balances"]==3
    with pytest.raises(NativeInputError,match="partial_context_cannot_execute"):
        market_context(a,cat,row,fetch=fresh,partial=True)
    def wrong(r,*,clock):
        t=clock();return L2("kraken","kraken:OTHER","USDT","USD",t,
            (Level(D(1),D(1000),t),),(Level(D("1.001"),D(1000),t),))
    with pytest.raises(NativeInputError,match="native_market_mismatch"):
        portfolio_context(a,cat,fetch=wrong,partial=True)

def test_intraday_retracement_does_not_latch_native_campaign():
    now=86400*20001+100;day=int(now//86400)
    p={"risk":{"session_anchor":{"day":datetime.fromtimestamp(now-86400,timezone.utc).date().isoformat(),
                                   "high_usd_minor":10000,"stopped_at":None}}}
    risk={"peak_usd_minor":10500,"day_open_usd_minor":10000}
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE native_risk_observations(id INTEGER PRIMARY KEY,day INTEGER,equity_minor INTEGER)")
        db.executemany("INSERT INTO native_risk_observations(day,equity_minor) VALUES(?,?)",[(day,10000),(day,10400),(day,10500)])
        assert buy_veto(db,p,risk,10500,10480,100,now) is None
        db.execute("INSERT INTO native_risk_observations(day,equity_minor) VALUES(?,?)",(day,10290))
        assert buy_veto(db,p,risk,10500,10480,100,now) is None
        assert buy_veto(db,p,risk,10500,9400,100,now) is not None
