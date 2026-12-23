import json,sqlite3,math
import pytest
from learning import swing35 as model,swing_watch35 as watch
from learning.paired15 import pack
T=14400*120000
KEY="normal/analog12"
M=model.MARKETS["XBT"][1]

def fixture(tmp_path,bar=T,change=None):
    p=tmp_path/"strategy-study"
    p.mkdir(exist_ok=True)
    for s in model.MARKETS:
        data=dict(url=f"https://api.kraken.com/0/public/OHLC?pair={s}USD&interval=240",
                observed=bar+1,rows=[[bar-(680-i)*14400,1,1,1,100+i%7] for i in range(680)])
        if change:change(data)
        (p/(s+"-240.json")).write_text(json.dumps(data))

def plan(t=T):
    return dict(at=t,bar=T,input="abc",picks={"analog12":dict(symbol="XBT",market=M,close=100.,edge=.06,hours=12)})

def books(t=T,px=100,size=2):
    return {M:dict(quote=dict(bid=str(px-.01),ask=str(px),bid_size=str(size),ask_size=str(size),
                 bid_at=str(t+1),ask_at=str(t+1),received_at=str(t+1.2)),base="BTC",currency="USD",
                 at=t+1.3,rules=dict(step=".0001",min_quantity=".0001",min_notional=".5"))}

def enter(w):
    a=model.step(w,KEY,plan(),books(),T,T+2)
    assert a["action"]=="buy" and 0<float(a["paid"])<=15
    assert w["position"]["expires"]==T+2+12*3600
    return a

def test_features_have_no_future():
    p=[50+i%19/9+math.sin(i/17) for i in range(650)]
    expected=model.forecast(p[:475],model.features(p[:475]),474)
    p[475:]=[1000.]*175
    got=model.forecast(p,model.features(p),474)
    assert expected==got and all(r["latest_label"]<=-1 for r in got["predictions"].values())
    with pytest.raises(ValueError):model.features(p[:470])
    assert model.forecast([1.]*500,model.features([1.]*500),499)["predictions"]["4"]["mean"]==0

def test_arms_ablation():
    s=dict(predictions={str(h):dict(mean=.04,prob=.6,q20=-.02) for h in model.HOURS},
           close=100,momentum=.01,up=False)
    a=model.shortlist({"XBT":s})
    assert "analog12" in a and "confirm12" not in a
    s["up"]=True
    assert "confirm12" in model.shortlist({"XBT":s})
    s["predictions"]["12"]["mean"]=.02
    assert "analog12" not in model.shortlist({"XBT":s})

@pytest.mark.parametrize("change",[lambda d:d.update(observed=T+30),
    lambda d:d.update(url="http://example.org"),lambda d:d["rows"].pop(30),
    lambda d:d["rows"][-1].__setitem__(4,"NaN"),lambda d:d["rows"][-1].__setitem__(0,T)])
def test_bad_data(tmp_path,change):
    fixture(tmp_path,change=change)
    with pytest.raises(ValueError):watch.snapshot(tmp_path,T+3)

def test_closed_features(tmp_path):
    fixture(tmp_path)
    db=sqlite3.connect(":memory:")
    watch.setup(db,T)
    watch.ingest(db,watch.snapshot(tmp_path,T+3),T+3)
    assert db.execute("select count(*) from outcomes").fetchone()==(0,)
    t=T+14400
    fixture(tmp_path,t)
    watch.ingest(db,watch.snapshot(tmp_path,t+3),t+3)
    assert db.execute("select distinct h from outcomes").fetchall()==[(4,)]
    assert db.execute("select count(*) from outcomes").fetchone()==(6,)

def test_stop_on_new_book_and_cost():
    w=model.wallet()
    a=enter(w)
    b=model.step(w,KEY,plan(),books(T+60,90),T+60,T+62)
    assert b["action"]=="trigger" and b["reason"]=="protection"
    assert model.step(w,KEY,plan(),{},T+120,T+122)["action"]=="wait"
    assert w["nav"] is None and w["position"] and w["cash"]!="100.00"
    c=model.step(w,KEY,plan(),books(T+180,90),T+180,T+182)
    assert c["action"]=="sell" and c["id"]==a["id"] and float(c["net"])<0
    assert float(w["cash"])==pytest.approx(100+float(c["net"]))
    assert w["closed"]==1

@pytest.mark.parametrize("book,why",[(books(T-2),"unpriced"),(books(T,size=.01),"liquidity"),
                             (books(T,105),"depleted"),({},"no_book")])
def test_blocked(book,why):
    w=model.wallet()
    assert model.step(w,KEY,plan(),book,T,T+2)["reason"]==why
    assert w["cash"]=="100.00" and not w["position"]

def test_adverse_costs_and_paused():
    w=model.wallet()
    assert model.step(w,"stress/analog12",plan(),books(),T,T+2)["reason"]=="initial_risk"
    w["paused"]=True
    assert model.step(w,KEY,plan(),books(),T,T+2)["action"]=="wait"

def test_restart(tmp_path):
    fixture(tmp_path)
    path=tmp_path/watch.FILE
    db=sqlite3.connect(path)
    watch.setup(db,T)
    head,r=watch.restore(db)
    p,a=watch.prepare(db,tmp_path,head,r,T+3)
    db.close()
    db=sqlite3.connect(path)
    watch.setup(db,T+4)
    assert watch.prepare(db,tmp_path,*watch.restore(db),T+5)==(p,a)
    r=watch.finish(db,r,p,a,books(T+4),T+4,T+6,{})
    assert r["wallets"]["normal/passive"]["position"]
    assert watch.prepare(db,tmp_path,*watch.restore(db),T+7) is None
    db.close()
    db=sqlite3.connect(path)
    head,restored=watch.restore(db)
    assert restored==r
    assert watch.panel(tmp_path)["forecasts"]==24
    assert watch.panel(tmp_path)["execution_authority"] is False
    p2,a2=watch.prepare(db,tmp_path,head,restored,T+65)
    assert not a2["picks"] and a2["held"]==[M]
    watch.finish(db,restored,p2,a2,{},T+66,T+67,{})
    assert watch.panel(tmp_path)["wallets"]["normal/passive"]["nav"] is None
    db.execute("update results set digest='invalid' where slot=?",(a2["slot"],))
    with pytest.raises(ValueError):watch.restore(db)
    db.close()

def test_expiry():
    w=model.wallet()
    enter(w)
    t=T+43204
    assert model.step(w,KEY,plan(),books(t),t,t+2)["reason"]=="expiry"
    assert model.step(w,KEY,plan(),books(t+60,105),t+60,t+62)["action"]=="sell"
    assert float(w["realized"])>0

def test_lot_change_no_sale():
    w=model.wallet()
    enter(w)
    b=books(T+20)
    b[M]["rules"]["step"]=".001"
    assert model.step(w,KEY,plan(),b,T+20,T+22)["reason"]=="lot_changed"
    assert w["nav"] is None and w["position"]
