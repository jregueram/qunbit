"""The native engine is the reference. Cash flows are quote-denominated unless verified."""
from contextlib import closing
from decimal import Decimal as D
import sqlite3

import pytest
from learning import discard_followup as probe
from paper_trading.forward_capture import _native_outcomes
from paper_trading.native_currency import FeePolicy, NativeInputError, NativeQuote
from paper_trading.native_execution_depth import l2_terms
from paper_trading.native_l2_depth88 import L2, Level
from paper_trading.native_signal_scan import NativeScanTerms

POLICY = FeePolicy(D(".001"), D(".05"), D(".0005"), D(".01"))
T = 10000.


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("""CREATE TABLE native_depth_usage(venue,market,side,price,spent,observed,
                       PRIMARY KEY(venue,market,side,price))""")
        yield con


def book(at=T, *, bid="9.99", ask="10", size=5, currency="USD", many=False):
    suffix = "Z" if currency == "EUR" else ""
    depth = L2("kraken", "kraken:X"+suffix+currency, "X", currency, at,
               (Level(D(bid), D(size), at),), (Level(D(ask), D(size), at),))
    if many:
        from dataclasses import replace
        depth = replace(depth, asks=depth.asks+(Level(D(ask)+D(".02"), D(size), at),),
                        bids=depth.bids+(Level(D(bid)-D(".02"), D(size), at),))
    return NativeQuote(depth.venue, depth.market, depth.base, depth.currency, depth.top(at)), depth


def fixture(q, minimum="1", capital=11):
    b = q.book.record()
    b["observed_at"] = b.pop("received_at")
    return dict(reference=q.currency, quote=b, equity_quote=capital, targets={"test":1}, fee_one_way=.001,
                native_cost=dict(step="1", min_quantity="1", min_notional=minimum,
                                 minimum_fee=".05", slippage=".0005", increment=".01"))


def rules(minimum):
    return dict(lot_step="1", min_quantity="1", min_notional=minimum)


def scan(db, q, depth, minimum):
    return NativeScanTerms(db, q, depth, cash=11, equity=11, held=0, policy=POLICY, rules=rules(minimum),
                           now=T, side="buy", stress_fraction=.001).plan(1)[0]


@pytest.mark.parametrize("minimum", ["9.985004", "9.985005", "9.985006", "10"])
def test_forward_exit_minimum_after_slippage(db, minimum):
    q, depth = book()
    entry = fixture(q, minimum)
    outcomes = _native_outcomes(entry, entry["quote"], .001)
    assert l2_terms(db, q, depth, "buy", 1, T, POLICY, **rules(minimum))[0].cash_delta == D("-10.06")
    if D(minimum) > D("9.985005"):
        with pytest.raises(NativeInputError, match="min_notional"):
            l2_terms(db, q, depth, "sell", 1, T, POLICY, **rules(minimum))
        assert scan(db, q, depth, minimum).reason == "min_notional"
        assert outcomes is None, "The study must not settle an impossible exit"
    else:
        assert scan(db, q, depth, minimum).reason is None
        assert outcomes is not None


def test_exact_quote_cash_including_adverse_increment(db):
    q, depth = book()
    entry = fixture(q)
    buy, sale = [l2_terms(db, q, depth, side, 1, T, POLICY, **rules("1"))[0] for side in ("buy", "sell")]
    row = _native_outcomes(entry, entry["quote"], .001)["test"]
    quote = 11*(row["gross_return"]-sum(row[k] for k in ("commission","slippage","spread","funding","compute_cost")))
    assert buy.cash_delta + sale.cash_delta == D("-.13")
    assert quote == pytest.approx(-.13)


def test_discard_adjusted_sale_minimum(monkeypatch):
    q, depth = book(T+300, bid="10", ask="10.01")
    monkeypatch.setattr(probe, "fetch_l2", lambda row: depth)
    monkeypatch.setattr(probe.time, "time", lambda: T+300)
    state, result = probe.measure({"min_quote":"10", "quantity_step":"1", "min_quantity":"1"},
                                  dict(cost="10.06", quantity="1", rate=".001"), T+300)
    assert state == "exit_below_minimum"
    assert "net_profit" not in result
    assert result["inventory_quantity"] == "1" and result["inventory_risk"]


def frozen(db, q, depth, *, fx=None, policy=POLICY, capital=11, minimum="1"):
    from paper_trading.native_valuation import capture_inputs
    entry = fixture(q, minimum=minimum, capital=capital)
    entry["native_cost"].update(minimum_fee=str(policy.minimum),slippage=str(policy.slippage))
    entry["native_cost"].update(capture_inputs(q, depth, policy, depth.received, fx, db=db, account_usd=capital))
    return entry


def calculate(entry, closing):
    import json
    detail = {}
    result = _native_outcomes(entry, closing["quote"], .001, detail=detail, exit_cost=closing["native_cost"])
    json.dumps(detail, allow_nan=False)
    return result, detail, detail["methods"]["test"]


def cross(currency, at, *, size=500, bid=".999", ask="1.001"):
    from paper_trading import usd139
    from paper_trading.v2_market import Book
    return NativeQuote("kraken", usd139.ROUTES[currency], currency, "USD",
                       Book(D(bid), D(ask), D(size), D(size), at, at, at))


def usd_epoch(db):
    db.execute("CREATE TABLE native_epoch(plan_json)")
    db.execute("""INSERT INTO native_epoch VALUES('{"cash_mode":"paper_usd_on_demand_139"}')""")


def test_no_undated_or_top_only_usd_promotion(db):
    entry = frozen(db, *book())
    closing = frozen(db, *book(T+300, bid="10.50", ask="10.51"))
    result, detail, row = calculate(entry, closing)
    assert result and D(row["net_profit_quote"]) > 0
    assert not detail["allow_usd_promotion"] and row["net_profit_usd"] is None
    assert "top_only" in row["limitations"]


@pytest.mark.parametrize("currency", ["USD", "USDT", "EUR"])
def test_cash_vs_quote_exact_conversion_and_stress(db, currency):
    from paper_trading import usd139
    usd_epoch(db)
    a = book(currency=currency, many=True)
    b = book(T+300, currency=currency, many=True)
    fx1 = None if currency == "USD" else cross(currency, T)
    fx2 = None if currency == "USD" else cross(currency, T+300)
    entry = frozen(db, *a, fx=fx1)
    closing = frozen(db, *b, fx=fx2)
    before = db.total_changes
    result, detail, row = calculate(entry, closing)
    assert db.total_changes == before
    assert result and D(row["net_profit_quote"]) == D("-.13")
    assert detail["allow_usd_promotion"] is (currency != "EUR")
    if currency == "USD":
        expected = D("-.13")
        assert row["conversion_in"] is None and row["conversion_out"] is None
    else:
        paid = usd139.convert(currency, D("-10.06"), fx1, T)
        received = usd139.convert(currency, D("9.93"), fx2, T+300)
        assert row["conversion_in"] == paid and row["conversion_out"] == received
        expected = D(paid["delta_usd"]) + D(received["delta_usd"])
        assert expected == D("-.27")
    assert D(row["net_profit_usd"]) == expected
    assert D(row["stressed_net_profit_usd"]) == 2*expected


@pytest.mark.parametrize("problem", ["missing","expired","insufficient","consumed"])
def test_unavailable_conversion_is_not_a_usd_pnl(db, problem):
    usd_epoch(db)
    entry = frozen(db, *book(currency="USDT", many=True), fx=cross("USDT", T))
    if problem == "consumed":
        db.execute("INSERT INTO native_depth_usage VALUES('kraken','kraken:USDTZUSD','sell','0.999','499',?)",(T,))
    fx = None if problem == "missing" else cross("USDT", T+270 if problem=="expired" else T+300,
                                                size=2 if problem=="insufficient" else 500)
    closing = frozen(db, *book(T+300, currency="USDT", many=True), fx=fx)
    result, detail, row = calculate(entry, closing)
    assert result and not detail["allow_usd_promotion"]
    assert row["net_profit_usd"] is None and D(row["net_profit_quote"]) == D("-.13")
    assert row["unconverted_currency"] == "USDT"


def test_capacity_prior_consumption_partial_execution_and_reprice(db):
    q, d = book(many=True, size=1)
    db.execute("INSERT INTO native_depth_usage VALUES(?,?,?,?,?,?)",(q.venue,q.market,"buy","10","1",T))
    entry = frozen(db, q, d, capital=40)
    closing = frozen(db, *book(T+300, many=True))
    result, detail, row = calculate(entry, closing)
    assert 0 < result["test"]["fill_ratio"] < 1
    assert row["entry"]["quantity"] == "1"
    assert row["entry"]["parts"][0]["price"] == "10.02"
    fill, _ = l2_terms(db, q, d, "buy", 1, T, POLICY, **rules("1"))
    assert D(row["entry"]["gross"]) == fill.gross
    assert D(row["entry"]["cash_delta"]) == fill.cash_delta
    assert db.execute("SELECT count(*) FROM native_depth_usage").fetchone() == (1,)
    assert detail["allow_usd_promotion"]


@pytest.mark.parametrize("problem", ["depth","min_lot","min_notional","order","expired"])
def test_unavailable_exit_preserves_inventory_and_cost(db, problem):
    entry = frozen(db, *book(many=True), capital=32)
    closing = frozen(db, *book(T+300, many=True, size=1 if problem=="depth" else 5))
    if problem=="min_lot":
        closing["native_cost"]["step"] = "2"
    if problem=="min_notional":
        closing["native_cost"]["min_notional"] = "30"
    if problem=="order":
        closing["native_cost"]["at"] = T-1
    if problem=="expired":
        closing["native_cost"]["at"] = T+361
    result, detail, row = calculate(entry, closing)
    assert result is None and not detail["allow_usd_promotion"]
    assert row["inventory_quantity"] == "3" and row["inventory_risk"]
    assert D(row["entry"]["cash_delta"]) < -30
    assert row.get("net_profit_quote") is None and row["net_profit_usd"] is None


def test_exact_increment_and_ceiling_fee_without_rounding_to_cents(db):
    policy = FeePolicy(D(".007"), D(".015"), D(".0005"), D(".005"))
    entry = frozen(db, *book(many=True), policy=policy)
    closing = frozen(db, *book(T+300, many=True), policy=policy)
    _, _, row = calculate(entry, closing)
    assert D(row["entry"]["gross"]) == D("10.005")
    assert D(row["entry"]["fee"]) == D(".075")
    assert D(row["exit"]["gross"]) == D("9.985")
    assert D(row["exit"]["fee"]) == D(".070")


def test_shadow_ceiling_aggregates_venues_without_replenishing_discounted_target():
    from paper_trading.native_valuation import prudent_ceiling
    first = prudent_ceiling(100, 0, ".1", ".5", ".05", 0, 100, "USD", None, T)
    assert D(first["maximum_addition_quote"]) == D("5")
    for venue_weight, target in [("0",".025"), (".05",".075")]:
        again = prudent_ceiling(100, 5, ".10", ".5", target, venue_weight, 100, "USD", None, T)
        assert D(again["maximum_addition_quote"]) == 0
        assert not again["execution_authority"]
    assert D(prudent_ceiling(100,12.50,1,.5,.5,.12,100,"USD",None,T)["remaining_usd"]) == 0
    assert D(prudent_ceiling(100,0,1,.5,.04,0,100,"USD",None,T)["maximum_addition_quote"]) == 4
    guarded = prudent_ceiling(100,0,1,D(".9")*D(".8")*D(".75"),.25,0,100,"USDT",cross("USDT",T),T)
    assert D(guarded["maximum_addition_quote"]) < D(guarded["remaining_usd"]) == D("13.50")


def test_quote_execution_study_replay_match_and_preserve_retry():
    from test_native_execution_depth88 import L2Execution
    case = L2Execution(methodName="test_multilevel_purchase_and_sale_actual_authority")
    case.setUp()
    try:
        q, d = case.make_depth()
        with closing(sqlite3.connect(case.path)) as con:
            entry = frozen(con, q, d, policy=case.p)
        t, receipt, q, d = case.buy()
        assert case.e.execute("request01", t["ticket_id"], q, case.p, depth=d, **case.rules) == receipt
        with closing(sqlite3.connect(case.path)) as con:
            exit_entry = frozen(con, q, d, policy=case.p)
        result, detail, row = calculate(entry, exit_entry)
        assert result and detail["allow_usd_promotion"]
        sale = case.e.quote(q, "sell", "2", case.p, depth=d, **case.rules)
        case.a.authorize("request02", sale["ticket_id"], case.signal(sale))
        out = case.e.execute("request02", sale["ticket_id"], q, case.p, depth=d, **case.rules)
        for ticket, actual, study in ((t,receipt,row["entry"]), (sale,out,row["exit"])):
            for k in ("gross","fee","quantity"):
                assert D(ticket["intent"]["fill"][k]) == D(actual["fill"][k]) == D(study[k])
        assert case.e.verify()["fills"] == 2
        assert D(row["net_profit_usd"]) == D(row["entry"]["cash_delta"]) + D(row["exit"]["cash_delta"])
    finally:
        case.doCleanups()


def test_two_usdt_positions_pay_two_fx_minima_and_share_one_capacity(db):
    from dataclasses import replace
    from paper_trading import usd139
    from paper_trading.native_execution_depth import liquidation_equity
    usd_epoch(db)
    db.executescript("""CREATE TABLE native_cash(venue,currency,amount);
                        INSERT INTO native_cash VALUES('kraken','USD','10');
                        CREATE TABLE native_positions(venue,market,base,currency,units,scale);
                        INSERT INTO native_positions VALUES('kraken','kraken:XUSDT','X','USDT',1,1);
                        INSERT INTO native_positions VALUES('kraken','kraken:YUSDT','Y','USDT',1,1);""")
    x, depth = book(currency="USDT", many=True)
    y = replace(x, market="kraken:YUSDT", base="Y")
    fx = cross("USDT", T, size=20)
    fx_depth = L2(fx.venue, fx.market, fx.base, "USD", T, (Level(fx.book.bid, D(20), T),),
                  (Level(fx.book.ask, D(20), T),))
    marks = {(q.venue,q.market):q for q in (x,y,fx)}
    depth_marks = {(d.venue,d.market):(d,POLICY,rules("1")) for d in (
        depth, replace(depth,market=y.market,base=y.base), fx_depth)}
    before = db.total_changes
    actual = liquidation_equity(db, marks, depth_marks, T, fx, require_full=True)
    assert actual == 10 + 2 * usd139.liquidation("USDT", D("9.93"), fx, T)
    assert actual < 10 + usd139.liquidation("USDT", D("19.86"), fx, T)
    assert db.total_changes == before
    db.execute("INSERT INTO native_depth_usage VALUES('kraken','kraken:USDTZUSD','sell','0.999','1',?)",(T,))
    with pytest.raises(NativeInputError, match="native_depth_consumed"):
        liquidation_equity(db, marks, depth_marks, T, fx, require_full=True)
    assert db.total_changes == before+1


def test_unspent_fx_capacity_checked_before_scan_does_not_reserve(db):
    q, depth = book(currency="USDT", many=True)
    fx = cross("USDT", T, size=20)
    terms = NativeScanTerms(db,q,depth,cash=11,equity=11,held=0,policy=POLICY,rules=rules("1"),now=T,
                            side="buy",stress_fraction=.001,protect_entry=True,fx=fx,on_demand=True)
    assert terms.plan(1)[0].reason is None
    db.execute("INSERT INTO native_depth_usage VALUES('kraken','kraken:USDTZUSD','buy','1.001','10',?)",(T,))
    changes = db.total_changes
    assert terms.plan(1)[0].reason == "conversion_unavailable"
    assert db.total_changes == changes


@pytest.mark.parametrize("currency", ["USD","USDT"])
def test_entry_shadow_reports_the_actual_gap_to_stop_without_reserving(db, currency):
    from paper_trading.native_signal_scan import remaining_entry_return
    from paper_trading.native_position_protection import LIMIT
    q, depth = book(currency=currency, many=True)
    leg = cross(currency,T) if currency!="USD" else None
    terms = NativeScanTerms(db,q,depth,cash=11,equity=11,held=0,policy=POLICY,rules=rules("1"),now=T,
                            side="buy",stress_fraction=.001,protect_entry=True,fx=leg,on_demand=True)
    mean = remaining_entry_return(D(".05"), D("9.8"), q.book.mid)
    assert 0 < mean < D(".05")
    before = db.total_changes
    study = terms.entry_diagnostics(1,mean)
    assert study["status"] == "shadow" and not study["execution_authority"]
    assert D(study["roundtrip_quote"]) == D(".13")
    assert sum(D(study[k]) for k in ("spread_quote","commissions_quote","depth_slippage_rounding_quote")) == D(".13")
    assert D(study["normal_net_margin_fraction"]) == mean-D(study["normal_cost_fraction"])
    assert D(study["stressed_cost_fraction"]) == 2*D(study["normal_cost_fraction"])
    if currency == "USD":
        assert D(study["stop_distance_fraction"]) == LIMIT-D(".13")/D("10.06")
        assert D(study["estimated_fx_cost_usd"]) == D(study["fx_reserve_fraction"]) == 0
    else:
        assert D(study["estimated_fx_cost_usd"]) == D(".14")
        assert D(study["fx_reserve_fraction"]) > 0
        assert not study["stressed_buffer_positive"]
    assert db.total_changes == before


def test_partial_sale_cannot_create_a_residual_below_the_minimum(db):
    from paper_trading.v2_market import SCALE
    q, d = book(many=True)
    def terms(n):
        return NativeScanTerms(db,q,d,cash=0,equity=40,held=n*SCALE,policy=POLICY,rules=rules("10"),
                               now=T,side="sell",stress_fraction=.001)
    # Two units per valid sale. Selling three of four is reduced to two.
    assert terms(4).plan(".75")[0].qty == 2*SCALE
    assert terms(3).plan(".5")[0].reason == "min_notional"
    assert terms(3).plan(1)[0].qty == 3*SCALE


def test_discard_quote_only_with_missing_or_depleted_exit(db, monkeypatch):
    q, d = book(many=True)
    row = dict(venue=q.venue, market_key=q.market, base=q.base, quote=q.currency,
               quantity_step="1", min_quantity="1",min_quote="1")
    entry = probe.entry(row, d, {}, T, policy=POLICY, previous={})
    assert D(entry["cost"]) == D("10.06")
    _, sale = book(T+300, many=True)
    monkeypatch.setattr(probe,"fetch_l2",lambda row:sale)
    monkeypatch.setattr(probe.time,"time",lambda:T+300)
    state, value = probe.measure(row, entry, T+300, policy=POLICY, previous={})
    assert state == "measured" and D(value["net_profit_usd"]) == D("-.13")
    depleted = {str(v.price):[str(v.quantity),v.at] for v in sale.bids}
    state, value = probe.measure(row, entry, T+300, policy=POLICY, previous=depleted)
    assert state == "exit_depth_unavailable" and value["inventory_risk"]
    assert value["inventory_quantity"]=="1" and value.get("net_profit_usd") is None


def test_same_asset_inventory_is_aggregated_before_each_venue_readmission(db):
    from paper_trading.native_epoch_execution import NativeEpochExecutor
    from paper_trading.native_valuation import prudent_ceiling
    from paper_trading.v2_market import Book
    db.executescript("""CREATE TABLE native_cash(venue,currency,amount);
                        INSERT INTO native_cash VALUES('kraken','USD','95');
                        CREATE TABLE native_positions(venue,market,base,currency,units,scale);
                        INSERT INTO native_positions VALUES('gate','gate:X_USDT','X','USDT',3,1);
                        INSERT INTO native_positions VALUES('mexc','mexc:XUSDT','X','USDT',2,1);""")
    marks = {}
    for venue, symbol in [("gate","gate:X_USDT"),("mexc","mexc:XUSDT")]:
        marks[venue,symbol] = NativeQuote(venue,symbol,"X","USDT",Book(D(1),D(1),D(100),D(100),T,T,T))
    fx = cross("USDT",T,bid="1",ask="1.0001")
    equity, exposure = NativeEpochExecutor._valuation(db,marks,T,fx)
    assert equity==100 and exposure["X"]==5
    # The pre-existing guard correctly reduces the 25% absolute limit. A model
    # requesting only 10% with a 0.5 committee discount has a lower limit, 5%.
    for own_weight in (D(".03"),D(".02")):
        raw_target = D(".10")-(D(".05")-own_weight)
        effective = own_weight+(raw_target-own_weight)*D(".50")
        assert (effective-own_weight)*equity == D("2.50")
        trial = prudent_ceiling(equity,exposure["X"],D(".10"),D(".50"),
                                effective,own_weight,equity,"USDT",fx,T)
        assert D(trial["maximum_addition_quote"])==0


@pytest.mark.parametrize("minimum,allowed", [("10.004999",True),("10.005",True),("10.005001",False)])
def test_buy_notional_boundary_before_adverse_rounding(db, minimum, allowed):
    q, depth = book(many=True)
    entry = frozen(db,q,depth,minimum=minimum)
    closing = frozen(db,*book(T+300,many=True,bid="10.1",ask="10.2"))
    _, detail, row = calculate(entry,closing)
    if allowed:
        assert l2_terms(db,q,depth,"buy",1,T,POLICY,**rules(minimum))[0].gross == D("10.01")
        assert D(row["entry"]["gross"]) == D("10.01")
    else:
        with pytest.raises(NativeInputError,match="min_notional"):
            l2_terms(db,q,depth,"buy",1,T,POLICY,**rules(minimum))
        assert row["reason"]=="min_notional" and not detail["allow_usd_promotion"]


def test_forward_real_persistence_retains_unsold_probe_without_label(tmp_path, db):
    import json
    from paper_trading import forward_capture
    from test_forward_capture import ForwardCaptureTests
    factory = ForwardCaptureTests()
    factory.setUp()
    try:
        def event(slot, forecast):
            e = factory.event(slot, 10., forecast=forecast)
            q,depth = book(factory.t, many=True)
            piece = frozen(db,q,depth,minimum="10")
            e.update(reference=q.currency, equity=11., native_cost=piece["native_cost"],
                     quote={k:float(v) for k,v in piece["quote"].items()})
            return e
        path = tmp_path/"valuation.sqlite3"
        first = forward_capture.observe(path,event(99900,True),lambda:factory.t)
        forward_capture.observe(path,event(first,True),lambda:factory.t)
        forward_capture.observe(path,event(first+300,False),lambda:factory.t)
        with closing(sqlite3.connect(path)) as ledger:
            assert ledger.execute("SELECT COUNT(*) FROM outcomes").fetchone()==(0,)
            sample = ledger.execute("SELECT detail FROM forward_events WHERE phase='exit'").fetchone()
            record = json.loads(sample[0])["valuation"]["methods"]["ridge"]
            assert record["reason"]=="min_notional"
            assert record["inventory_risk"] and record["inventory_quantity"]=="1"
            assert record["net_profit_usd"] is None
    finally:
        factory.doCleanups()
