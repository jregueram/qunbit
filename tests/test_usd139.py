from test_native_epoch_rehearsal88 import fixture
from scripts import native_owner_cutover as cutover
from paper_trading import native_owner_activation
from paper_trading.native_owner_runtime import SCHEMA
import sqlite3
from contextlib import closing
from test_eur125 import depth,balances,pipeline,policy_for,run_native_signal,NativeRehearsalAuthority,eur
from paper_trading import usd139
from paper_trading.native_currency import NativeInputError,NativeQuote
from scripts.rotate_owner_paper import genesis
from decimal import Decimal as D
from uuid import uuid4
import pytest,json,time


@pytest.mark.parametrize("currency,reduction",[("USDT",False),("EUR",False),("USDT",True)])
def test_sweep(tmp_path,monkeypatch,currency,reduction):
    path=tmp_path/"data/qunbit-v02/paper_v2.sqlite3"
    fixture(path)
    monkeypatch.setattr(cutover,"ROOT",tmp_path)
    monkeypatch.setattr(native_owner_activation,"ROOT",tmp_path)
    cutover.migrate(path,fresh_start=True)
    with closing(sqlite3.connect(path)) as db,db:
        db.execute(SCHEMA)
        epoch=db.execute("select plan_sha from native_epoch").fetchone()[0]
    request=str(uuid4())
    tool=tmp_path/".tools"
    tool.mkdir(exist_ok=True)
    (tool/"approved-android.json").write_text(json.dumps(dict(owner_rollover=dict(
        expected_epoch=epoch,request_id=request,usd_on_demand=True))))
    genesis(path,tmp_path/"archives",epoch,request)
    now=int(time.time()//300)*300+320
    def restart():
        return NativeRehearsalAuthority(path,account_scope="owner",clock=lambda:now)
    def trade(a,bid,ask,*,calm_history=False):
        with a.executor.transaction(write=False) as db:
            _,plan=a.executor.epoch(db)
            assert usd139.active(db)
        symbol="TEST"+currency
        book=depth(symbol,"TEST",currency,bid,ask,now)
        row=dict(venue="kraken",market_key="kraken:"+symbol,market_id=symbol,
                 base="TEST",quote=currency,manual_available=True,catalog_observed_at=now,
                 quantity_step="1",min_quantity="1",min_quote="1")
        key=("kraken",usd139.ROUTES[currency])
        e=depth(key[1].split(":")[1],currency,"USD","1.0000","1.0001",now)
        fx=NativeQuote(*key,currency,"USD",e.top(now))
        with pytest.raises(NativeInputError):usd139.convert(currency,D("-100000"),fx,now)
        with pytest.raises(NativeInputError):usd139.convert(currency,D("10"),fx,now+100)
        rules=dict(lot_step="1",min_quantity="1",min_notional="1")
        def policy(r):
            return policy_for(plan,r,None,now,operational=True)
        books={key:(e,policy(eur.row(now)),eur.RULES),
               ("kraken",row["market_key"]):(book,policy(row),rules)}
        end=now//300*300
        bars=[(end-300*(59-i),3.93+.018*i,end-300*(59-i)) for i in range(60)]
        if calm_history:
            # Same close and final momentum, less movement before the signal.
            bars=[(t,max(p,bars[-6][1]),k) for t,p,k in bars]
        if reduction and bid=="4.99":
            from learning import quote_forecast138 as anchor
            from paper_trading import market_feedback119
            monkeypatch.setattr(anchor,"entry_budget",lambda *args:dict(factor=.875))
            monkeypatch.setattr(market_feedback119,"read",lambda *args:dict(size_factor=.9))
        return run_native_signal(a,row,bars,book,registry=pipeline.Registry(),signal_cycle=str(now),
            news_fresh=True,marks={key:fx},traded=[1]*5,execute=True,depth_marks=books,
            usdt_usd=fx if currency=="USDT" else None,
            forecast=lambda **kw:dict(target_fraction=.40,forecast_used=.14,
                                      method="ridge_cpu",input_digest="a"*64))
    a=restart()
    assert balances(a)=={eur.USD:D(100)}
    now+=31
    if currency=="EUR":
        blocked=trade(a,"4.99","5")
        assert blocked.get("reason")=="entry_currency_restricted"
        assert balances(a)=={eur.USD:D(100)}
        with a.executor.transaction(write=False) as db:
            assert db.execute("SELECT count(*) FROM native_order_tickets").fetchone()[0]==0
            with pytest.raises(NativeInputError,match="entry_currency_restricted"):
                a.executor._entry_reference(db,*a.executor.epoch(db),"buy","EUR")
        # Reproduce a pre-restriction holding in this isolated fixture only.
        # Restore today's policy before restart, liquidation and tamper checks.
        with monkeypatch.context() as legacy:
            legacy.setattr(usd139,"ENTRY_QUOTES",usd139.ENTRY_QUOTES|{"EUR"})
            buy=trade(a,"4.99","5")
        assert "EUR" not in usd139.ENTRY_QUOTES
    elif reduction:
        blocked=trade(a,"4.99","5")
        assert blocked.get("reason")=="entry_loss_stress27"
        assert balances(a)=={eur.USD:D(100)}
        with a.executor.transaction(write=False) as db:
            assert db.execute("select count(*) from native_order_tickets").fetchone()[0]==0
        buy=trade(a,"4.99","5",calm_history=True)
    else:
        buy=trade(a,"4.99","5")
    assert buy["status"]=="native_rehearsal_fill",str(buy)[:500]
    debit=D(buy["receipt"]["usd_conversion"]["delta_usd"])
    assert -debit<=D("25")
    trace=buy["screen"]["allocation_trace"]
    auth=buy["decision"]["native_authorization"]
    entry=buy["screen"]["entry_reference"]
    mid=D(entry["midpoint"])
    nominal=D(buy["receipt"]["fill"]["quantity"])*mid
    assert D(auth["fx_allowance"])==nominal*D(trace["fx_reserve_fraction"])
    assert abs(D(auth["expected_net"])-nominal*D(trace["after_reserve_fraction"])) < D("1e-15")
    if reduction:
        assert trace["risk143"]["anchor_factor"]==.875 and trace["risk143"]["memory_factor"]==.9
        assert trace["risk143"]["capped_target"]==pytest.approx(.2485,abs=.001)
        assert .19<trace["effective_target"]<.197
        assert -debit<=D("19.68")
    assert buy["screen"]["allocation_trace"]["risk143"]["limit_fraction"]==.25
    assert D(buy["screen"]["allocation_trace"]["fx_reserve_fraction"])>0
    assert debit<0 and balances(restart())=={eur.USD:D(100)+debit}
    now+=31
    sell=trade(restart(),"9.50","9.51")
    assert sell["status"]=="native_rehearsal_fill",str(sell)[:500]
    credit=D(sell["receipt"]["usd_conversion"]["delta_usd"])
    assert credit>0 and balances(restart())=={eur.USD:D(100)+debit+credit}
    assert restart().executor.verify()["positions"]==0
    from paper_trading.native_owner_runtime import NativeOwnerRuntime
    runtime=object.__new__(NativeOwnerRuntime)
    runtime.authority=a
    stats=runtime.stats()
    assert D(stats["fees_by_currency"]["USD"])==sum(D(r["receipt"]["usd_conversion"]["fee_usd"]) for r in (buy,sell))
    from paper_trading.market_feedback119 import closed
    learned,=closed([buy["receipt"],sell["receipt"]])
    assert learned["currency"]=="USD" and D(learned["net"])==debit+credit
    with a.executor.transaction() as db:
        raw=db.execute("select receipt from native_order_fills order by rowid limit 1").fetchone()[0]
        changed=json.loads(raw)
        changed["usd_conversion"]["delta_usd"]="1000"
        db.execute("update native_order_fills set receipt=? where receipt=?",(json.dumps(changed),raw))
    with pytest.raises(NativeInputError):
        restart()
