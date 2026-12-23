from decimal import Decimal as D
from types import SimpleNamespace
import sqlite3
from paper_trading import native_exit_study as study

def test_net_peak_is_scoped_to_inventory_and_first_crossing(monkeypatch,tmp_path):
    db=sqlite3.connect(tmp_path/"study.db")
    db.execute("create table native_order_fills(request_id,receipt)")
    db.execute("""insert into native_order_fills values('first','{"epoch_sha256":"e","fill":{"market":"v:x"}}')""")
    quote=SimpleNamespace(market="v:x",venue="v",currency="USD")
    fill=SimpleNamespace(gross=D("111"),fee=D(1))
    monkeypatch.setattr(study,"l2_terms",lambda *a,**kw:(fill,[]))
    monkeypatch.setattr(study,"remaining_basis_usd",lambda *a:D(100))
    def sample(t):
        study.sample(db,"e",{},quote,None,100,None,dict(quantity_step=1,min_quantity=1,min_quote=1),t,None)
    sample(1)
    db.commit();db.close()
    db=sqlite3.connect(tmp_path/"study.db")
    fill.gross=D("200");sample(1);sample(.5)
    assert db.execute("select peak_profit_usd,checked from native_exit_study").fetchone()==("10",1)
    fill.gross=D("106");sample(2)
    fill.gross=D("103");sample(3)
    assert db.execute("select peak_profit_usd,triggered,trigger_profit_usd from native_exit_study").fetchone()==("10",2,"5")
    db.execute("""insert into native_order_fills values('next','{"epoch_sha256":"e","fill":{"market":"v:x"}}')""")
    sample(4)
    assert db.execute("select triggered from native_exit_study where receipt='next'").fetchone()==(None,)
