"""Offline owner wallet, no external broker or production database."""
import json
import time
from decimal import Decimal as D
from uuid import uuid4

import pytest
from contextlib import closing
import sqlite3
from scripts.rotate_owner_paper import genesis
from scripts import native_owner_cutover as cutover
from paper_trading import native_owner_activation
from test_native_epoch_rehearsal88 import fixture
from test_iex123 import NativeRehearsalAuthority, L2, Level, pipeline, policy_for, run_native_signal
from paper_trading import native_eur124 as eur
from paper_trading.native_currency import NativeInputError


def depth(symbol, base, quote, bid, ask, now):
    return L2("kraken","kraken:"+symbol,base,quote,now,
              (Level(D(bid),D(50000),now-1),),(Level(D(ask),D(50000),now-1),))


def balances(a):
    with a.executor.transaction(write=False) as db:
        return {(v,c):D(x) for v,c,x in db.execute("SELECT * FROM native_cash")}


def trade(a, now, bid, ask):
    with a.executor.transaction(write=False) as db:
        epoch,plan=a.executor.epoch(db)
    book=depth("TESTEUR","TEST","EUR",bid,ask,now)
    row=dict(venue="kraken",market_key="kraken:TESTEUR",market_id="TESTEUR",
             base="TEST",quote="EUR",manual_available=True,catalog_observed_at=now,
             quantity_step="1",min_quantity="1",min_quote="1")
    e=depth("ZEURZUSD","EUR","USD","1.0744","1.0745",now)
    marks={eur.KEY:eur.NativeQuote(*eur.KEY,"EUR","USD",e.top(now))}
    rules=dict(lot_step="1",min_quantity="1",min_notional="1")
    def policy(r):
        return policy_for(plan,r,None,now,operational=True)
    books={eur.KEY:(e,policy(eur.row(now)),eur.RULES),
           ("kraken",row["market_key"]):(book,policy(row),rules)}
    end=now//300*300
    bars=[(end-300*(59-i),3.93+.018*i,end-300*(59-i)) for i in range(60)]
    return run_native_signal(a,row,bars,book,registry=pipeline.Registry(),signal_cycle=str(now),
        news_fresh=True,marks=marks,traded=[1]*5,execute=True,depth_marks=books,
        forecast=lambda **kw:dict(target_fraction=.10,forecast_used=.14,
                                  method="ridge_cpu",input_digest="a"*64))


def test_owner_eur_paper_restart(tmp_path,monkeypatch):
    path=tmp_path/"data/qunbit-v02/paper_v2.sqlite3"
    fixture(path)
    monkeypatch.setattr(cutover,"ROOT",tmp_path)
    monkeypatch.setattr(native_owner_activation,"ROOT",tmp_path)
    cutover.migrate(path,fresh_start=True)
    from paper_trading.native_owner_runtime import SCHEMA
    with closing(sqlite3.connect(path)) as db,db:
        db.execute(SCHEMA)
        old=db.execute("SELECT plan_sha FROM native_epoch").fetchone()[0]
    epoch=genesis(path,tmp_path/"archives",old,str(uuid4()),capital="2000.00")["epoch"]
    now=int(time.time()//300)*300+320
    def restart():
        return NativeRehearsalAuthority(path,account_scope="owner",clock=lambda:now)
    a=restart()
    e=depth("ZEURZUSD","EUR","USD","1.0744","1.0745",now)
    r=eur.apply(a.executor,epoch,e,{},None,{})
    a=restart()
    initial=balances(a)
    assert initial=={eur.USD:D(1600),eur.EUR:D(r["eur"])}
    assert eur.apply(a.executor,epoch,e,{},None,{})==r
    assert balances(restart())==initial
    now+=31
    buy=trade(a,now,"4.99","5")
    assert buy["status"]=="native_rehearsal_fill",json.dumps(buy,default=str)[:800]
    fill=buy["receipt"]["fill"]
    assert (fill["venue"],fill["currency"])==("kraken","EUR")
    held=balances(a)
    assert held[eur.USD]==initial[eur.USD] and held[eur.EUR]==initial[eur.EUR]-D(fill["gross"])-D(fill["fee"])
    a=restart()
    assert a.executor.verify()["positions"]==1 and balances(a)==held
    now+=31
    sell=trade(a,now,"6.50","6.51")
    assert sell["status"]=="native_rehearsal_fill",json.dumps(sell,default=str)[:800]
    assert sell["decision"]["evidence"]["position_protection"]["trigger"]=="intraday_net_target"
    a=restart()
    assert a.executor.verify()["positions"]==0
    assert balances(a)[eur.USD]==initial[eur.USD] and balances(a)[eur.EUR]>initial[eur.EUR]


def test_requires_verified_eur_pair():
    with pytest.raises(NativeInputError):
        eur.cross("EUR",{},None)
