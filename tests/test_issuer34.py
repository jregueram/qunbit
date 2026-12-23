"""Offline, no trading accounts. Match to an exact issuer before scheduling a review."""
from types import SimpleNamespace
from contextlib import closing
import sqlite3
import pytest
from agents import issuer34 as n,editorial
from learning import issuer_watch34 as w
from paper_trading.universe_strategy import add_rotation

NOW=1797982200

def record(host,title,age=180,received=NOW-2):
    return {"timestamp":received,"data":[dict(title=title,summary="",url="https://"+host+"/story",
                                        published_at=n.iso(NOW-age))]}

def pair(a="Nvidia faces chip export controls",b="AI export rules announced by US lawmakers for Nvidia"):
    return dict(tech_cnbc=record("www.cnbc.com",a),stocks_marketwatch=record("www.marketwatch.com",b))

def snapshot(db,records,now=NOW,series=()):
    db.executescript(w.SCHEMA)
    return w.update(db,None,records,now,False,lambda root,at,keys:{"NVDA":series})

@pytest.mark.parametrize("text",["NVDAON","NVDAX hits a high","NVIDIA tokenized shares","AINVDA","NVDA_USDT","NVDA USDT","NVDAG","nvidias","The CEO","an apple a day"])
def test_ignore_tokens_and_ambiguous_words(text):
    assert "NVDA" not in n.identify(text)

def test_read_before_translation_and_restore_coverage():
    rows=pair()
    rows["mundo"]=record("www.bbc.com","La exportación de chips afecta a NVIDIA")
    rows["mundo"]["data"][0]["url"]="https://www.bbc.com/mundo/articles/ejemplo"
    panel=n.merge(dict(items=[],market_feeds=[]),rows,NOW)
    assert all(a["symbols34"]==["NVDA"] for a in panel["items"])
    assert n.identify("Jensen Huang comenta la sucesión")==("NVDA",)
    assert n.identify("Sundar Pichai and Tim Cook") and "MSFT" in n.identify("Microsoft cuts guidance")
    assert n.groups(n.stories(rows,NOW)[0],NOW)[0]["independent"]==3
    assert n.event("Jensen Huang discusses management")=="Dirección y sucesión"

def test_receipts_and_dates():
    for host,age,recv in [("www.cnbc.com.bad",500,NOW),("www.cnbc.com",1,NOW-2),
                          ("www.cnbc.com",4000,NOW-3600),("www.cnbc.com",259200,NOW-1),
                          ("www.cnbc.com",10,NOW+1)]:
        assert not n.stories(dict(tech_cnbc=record(host,"Nvidia earnings",age,recv)),NOW)[0]
    rec=pair()
    rec["tech_cnbc"]["data"][0]["published_at"]="2026-12-22T12:12:12"
    assert len(n.stories(rec,NOW)[0])==1

def test_duplicates_and_unrelated_themes_do_not_prioritize():
    for rec in [pair(b="Nvidia faces chip export controls!"), pair(b="Jensen Huang explains succession"),
                pair(b="Nvidia and Microsoft review export controls")]:
        assert not any(g["until"] for g in n.groups(n.stories(rec,NOW)[0],NOW))

def test_real_rotation_slots_not_orders():
    with closing(sqlite3.connect(":memory:")) as db:
        registry=SimpleNamespace(issuer34=snapshot(db,pair()))
        keys=["alpaca_iex:"+s for s in ("JPM","AMD","NVDA")]
        old,new={},{}
        stocks=dict.fromkeys(keys,1)
        add_rotation(old,stocks,keys,2)
        ranked=n.prioritize(keys,registry,{}, {},NOW)
        add_rotation(new,stocks,ranked,2)
        assert list(old)==keys[:2] and list(new)==[keys[-1],keys[0]]
        stocks={k:dict(market_key=k) for k in keys}
        final={}
        n.rotate(final,stocks,keys,registry,{},{},NOW,add_rotation)
        evidence=final[keys[-1]]["issuer_review34"]
        assert evidence["without"]==list(old) and evidence["with_news"]==list(new)
        assert evidence["order_authority"] is False
        assert "issuer_review34" not in stocks[keys[-1]]
        pinned={keys[0]:stocks[keys[0]],keys[1]:stocks[keys[1]]}
        n.rotate(pinned,stocks,keys[-1:],registry,{},{},NOW,add_rotation)
        assert list(pinned)==keys[:2]
        assert n.prioritize(keys[:2],registry,{}, {},NOW)==keys[:2]
        assert n.prioritize(keys,registry,{keys[0]:1},{},NOW)[0]==keys[0]
        assert n.prioritize(keys,registry,{},{keys[2]:NOW-30},NOW)==keys
        assert n.prioritize(keys,registry,{}, {},NOW+151)==keys
        assert n.hold(registry,keys[-1],"buy",NOW) is None
        assert n.hold(registry,keys[-1],"sell",NOW) is None

def test_halt_cannot_bar_sales_and_not_a_rumour():
    with closing(sqlite3.connect(":memory:")) as db:
        registry=SimpleNamespace(issuer34=snapshot(db,pair("Nvidia trading halted", "Exchange reports NVDA trading is suspended during session")))
        assert dict(market="alpaca_iex:NVDA",**n.hold(registry,"alpaca_iex:NVDA","buy",NOW))["reason"]=="issuer_trading_suspension"
        assert n.hold(registry,"alpaca_iex:NVDA","sell",NOW) is None
        assert n.hold(registry,"gate:NVDA_USDT","buy",NOW) is None
        assert n.hold(registry,"alpaca_iex:NVDA","buy",NOW+180) is None
        assert n.event("Is Nvidia trading halted?")!=n.SUSPENDED

def test_follow_up_survives_restart_without_reactivating(tmp_path):
    key=tmp_path/w.NAME
    start=NOW-36000
    marks=[(n.iso(start)[:10],start,start+60,140.)]
    with closing(sqlite3.connect(key)) as db:
        for _ in range(2):
            row=snapshot(db,pair(),series=marks)["items"][0]
            assert row["affordable"] is False and row["review_price"] is None
        assert db.execute("select count(*) from events").fetchone()[0]==1
    with closing(sqlite3.connect(key)) as db:
        for j in range(1,61):
            t=start+86400*j
            marks.append((n.iso(t)[:10],t,t+60,140.+j))
        result=snapshot(db,{},NOW+86400*22,marks)
        row=result["items"][0]
        assert row["state"]=="Seguimiento histórico" and row["observations"]==21 and row["until"]==0
        assert db.execute("select horizon from outcomes").fetchall()==[(20,)]
        assert snapshot(db,{},NOW+86400*62,marks)["items"]==[]
        assert db.execute("select count(*) from observed").fetchone()[0]==60
        assert db.execute("select count(*) from outcomes").fetchone()[0]==2
        db.execute("update events set snapshot='{}'")
        with pytest.raises(ValueError):snapshot(db,{},NOW+86400*63,marks)
