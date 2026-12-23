from pathlib import Path
from decimal import Decimal as D
from contextlib import closing
from dataclasses import replace
from datetime import datetime,timezone
import sqlite3,time
import pytest
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_currency import NativeQuote,FeePolicy,NativeInputError,Settlement
from paper_trading.native_signal_scan import NativeScanTerms
from paper_trading.native_execution_depth import liquidation_equity,dust_repair,l2_terms
from paper_trading.native_operational_risk import buy_veto
from test_runtime_stability96 import make_authority
from backend.native_activity98 import activity,snapshot,factual_answer,MODEL
from learning.securities_research98 import rows_csv,store,status,learn,isin_ok
from backend import qwen_panel

NOW=10000.
SCALE=100000000
RULES=dict(lot_step="1",min_quantity="2",min_notional="1")
POLICY=FeePolicy(D(".001"),D(".01"),D(".0005"),D(".01"))

def books(askqty=1):
    b=L2("kraken","kraken:XUSD","X","USD",NOW,
         (Level(D("4.99"),D(100),NOW),),(Level(D("5"),D(askqty),NOW),))
    return NativeQuote(b.venue,b.market,b.base,b.currency,b.top(NOW)),b

def db_fixture():
    db=sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE native_depth_usage(venue,market,side,price,spent,observed);
    CREATE TABLE native_cash(venue,currency,amount);
    CREATE TABLE native_positions(venue,market,base,currency,units,scale);
    INSERT INTO native_cash VALUES('kraken','USD','90');
    INSERT INTO native_positions VALUES('kraken','kraken:XUSD','X','USD',100000000,100000000);""")
    return db

def test_sell_no_repurchase_and_no_dust():
    with closing(db_fixture()) as db:
        q,b=books()
        t=NativeScanTerms(db,q,b,cash=D(80),equity=D(100),held=5*SCALE,policy=POLICY,rules=RULES,now=NOW,side="sell",stress_fraction=D(".002"))
        p,*_=t.plan(.21)
        assert p.reason is None and p.qty==3*SCALE
        p,*_=t.plan(1)
        assert p.reason is None and p.qty==5*SCALE

def test_dust_zero_liquidation_without_erasing_inventory():
    with closing(db_fixture()) as db:
        q,b=books(100);m={(q.venue,q.market):q};dm={(q.venue,q.market):(b,POLICY,RULES)}
        assert liquidation_equity(db,m,dm,NOW)==D(90)
        f,_=l2_terms(db,q,b,"buy",D(2),NOW,POLICY,**RULES)
        assert dust_repair(db,q,b,POLICY,RULES,f,NOW)
        f3,_=l2_terms(db,q,b,"buy",D(3),NOW,POLICY,**RULES)
        assert not dust_repair(db,q,b,POLICY,RULES,f3,NOW)
        assert liquidation_equity(db,m,dm,NOW,fill=f)>D(90)
        assert db.execute("SELECT units FROM native_positions").fetchone()==(SCALE,)
        with pytest.raises(NativeInputError,match="native_risk_depth_missing"):
            liquidation_equity(db,m,{},NOW)

def test_prior_two_percent_drop_allows_regular_and_repair_purchases():
    now=86400*20001+100;day=int(now//86400)
    p={"risk":{"session_anchor":{"day":datetime.fromtimestamp(now-86400,timezone.utc).date().isoformat(),
                                   "high_usd_minor":10000,"stopped_at":None}}}
    risk={"peak_usd_minor":10000,"day_open_usd_minor":10000,"observed_equity_usd_minor":9950}
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE native_risk_observations(id INTEGER PRIMARY KEY,day INTEGER,equity_minor INTEGER)")
        db.execute("INSERT INTO native_risk_observations(day,equity_minor) VALUES(?,?)",(day,9950))
        assert buy_veto(db,p,risk,9700,9910,280,now,repair=True) is None
        assert buy_veto(db,p,risk,9700,9910,280,now) is None
        db.execute("INSERT INTO native_risk_observations(day,equity_minor) VALUES(?,?)",(day,9700))
        assert buy_veto(db,p,risk,9700,9910,280,now,repair=True) is None

def test_campaign_facts_no_legacy_and_no_llm(tmp_path,monkeypatch):
    a=make_authority(tmp_path,monkeypatch)
    d=a.directory
    assert activity(d,{})["items"]==[]
    snap=snapshot(d)
    assert snap["counts"]=={} and snap["latest_trade"] is None
    ans=factual_answer("Cuantas operaciones ha hecho la cartera?",snap)
    assert "0 operaciones" in ans and "CHF" not in ans
    qwen_panel._busy=True
    saved=[]
    monkeypatch.setattr(qwen_panel.qwen_conversation,"finish",lambda *a,**kw:saved.append((a,kw)))
    qwen_panel.answer(d,"owner","id","Cuantas operaciones ha hecho la cartera?",{"native":snap},[])
    assert saved[0][1]["model"]==MODEL
    assert "0 operaciones" in saved[0][0][3]
    assert not qwen_panel._busy

def test_delayed_source_keeps_origin_and_never_grants_execution(tmp_path):
    now=1796936400.
    assert isin_ok("ES0113900J37") and not isin_ok("ES0113900J38")
    head="TradingDateTime;InstrumentIdentificationCode;Price;MissingPrice;PriceCurrency;PriceNotation;Quantity;VenueOfExecution;TradingSystem;PublicationDateTime;VenueOfPublication;TransactionIdentificationCode;Flags\n"
    def row(t,flag="",id="A",price="5"):
        a=datetime.fromtimestamp(t,timezone.utc).isoformat()
        return f"{a};ES0113900J37;{price};;EUR;MONE;100;XMAD;CLOB;{a};XMAD;{id};{flag}\n"
    body=(head+row(now-3600)+row(now-2700,id="B")+row(now-1800,id="C")+row(now-1800,flag="CANC",id="D")+row(now+1,id="E")).encode()
    records,n,ids=rows_csv(body,"bme_EQ","equity",now)
    assert n==3 and ids==1 and all(r[4]=="EUR" for r in records)
    store(tmp_path,"bme_EQ","equity",body,now);learn(tmp_path,now)
    st=status(tmp_path)
    assert st["execution_authority"] is False
    assert st["observed_instruments"][0]["instruments"]==1
    assert st["forecasts"]==1 and st["matured"]==0
    body=(head+row(now+1800,id="F",price="6")).encode()
    store(tmp_path,"bme_EQ","equity",body,now+3600);learn(tmp_path,now+3600)
    assert status(tmp_path)["matured"]==1
