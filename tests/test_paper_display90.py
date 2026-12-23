import sqlite3,json
from backend.paper_display import projection,historical_usd_points
from paper_trading.v2_market import stamp
from paper_trading.v2_stream import PUBLIC_SOURCES

def test_indicative_projection_never_relabels_raw_cash():
    s={"equity_chf":80,"cash_chf":40,"balances":[{"asset":"CHF","value_chf":40},{"asset":"BTC","value_chf":40,"quantity":"1"}]}
    ref={"values":{"USD":{"available":True,"chf_per_unit":.8,"equity":100,"cash":50},"USDT":{"equity":101}}}
    p=projection(s,ref)
    assert p["equity_usd"]==100 and p["cash_usd_mark"]==50 and p["settlement_migrated"] is False
    assert p["positions"][0]["value_usd"]==50 and len(p["positions"])==1
    assert s["cash_chf"]==40
    p=projection(s,{"values":{}})
    assert p["cash_usd_mark"] is None and not p["valuation_fresh"]

def test_history_does_not_use_present_rate():
    c=sqlite3.connect(":memory:")
    c.execute("CREATE TABLE cycles(at REAL,source TEXT,books TEXT)")
    for t,b in ((1000,.8),(1100,.9),(1200,.75)):
        at=t if t!=1200 else 1000
        c.execute("INSERT INTO cycles VALUES(?,?,?)",(t,PUBLIC_SOURCES[0],json.dumps({"USD":{"bid":b,"ask":b,"bid_at":at,"ask_at":at}})))
    result=historical_usd_points(c,[(1000,8000),(1100,9000),(1200,7500),(1300,8000)])
    assert [r["value_usd"] for r in result]==[100,100]
