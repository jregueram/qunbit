"""One-time owner-authorized virtual custody allocation with immutable replay.

No exchange account, order API, payment or withdrawal. The existing $100 paper
campaign is debited for observed USDT/USD conversion costs; the resulting USDT
is credited to two independent virtual venues. Never reinitialize a wallet.
"""
from decimal import Decimal as D, ROUND_FLOOR
import json
from pathlib import Path
from paper_trading.native_currency import NativeQuote,FeePolicy,decimal,settle,NativeInputError
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.v2_market import Book,SCALE
SCHEMA="""CREATE TABLE IF NOT EXISTS native_initial_allocation(
 id INTEGER PRIMARY KEY CHECK(id=1),digest TEXT NOT NULL,receipt TEXT NOT NULL)"""
POLICY={"scope":"owner","mode":"paper","kind":"virtual_initial_venue_allocation_v95",
        "kraken_usd_pct":40,"gate_usdt_pct":30,"mexc_usdt_pct":30}
CROSS=("kraken","kraken:USDTZUSD","USDT","USD")

def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def terms(quote,policy,rules,budget,now):
    step=decimal(rules["lot_step"],positive=True)
    require(step*SCALE==int(step*SCALE),"allocation_precision")
    hi=int((min(quote.book.ask_size,budget/quote.book.ask)/step).to_integral_value(rounding=ROUND_FLOOR));lo=0
    relaxed=dict(lot_step=step,min_quantity=step,min_notional=D("0.00000001"))
    while lo<hi:
        mid=(lo+hi+1)//2
        try:
            f=settle(quote,"buy",step*mid,now,policy,**relaxed);ok=f.gross+f.fee<=budget
        except NativeInputError as e:
            if e.reason=="cost_exceeds_gross":ok=True
            else:raise
        if ok:lo=mid
        else:hi=mid-1
    return settle(quote,"buy",step*lo,now,policy,**rules)

def opening(plan):
    value=plan["reset_event"]["new_capital_usd"]
    require(value in ("100.00","2000.00"),"allocation_capital")
    return D(value)

def body(epoch,plan,quote,rules,now):
    require(plan["kind"]=="native_owner_fresh_paper_v1" and plan["positions"]==[] and
            plan["balances"]==[{"venue":"kraken","currency":"USD","amount":plan["reset_event"]["new_capital_usd"]}],
            "allocation_campaign")
    require((quote.venue,quote.market,quote.base,quote.currency)==CROSS,"allocation_cross_identity")
    quote.validate(now)
    require(0<=now-plan["at"] and D(".98")<=quote.book.bid<=quote.book.ask<=D("1.02")
            and (quote.book.ask-quote.book.bid)/quote.book.mid<=D(".005"),"allocation_cross_risk")
    # Same conservative stablecoin conversion rate as existing fee schedule.
    policy=FeePolicy(D(".002"),D(plan["fee_minima"]["USD"]),D(".0005"),D(".01"))
    f=terms(quote,policy,rules,opening(plan)*D(".60"),now)
    half=(f.quantity/2).quantize(D(".00000001"),rounding=ROUND_FLOOR)
    cash=opening(plan)-f.gross-f.fee
    require(half>0 and cash>=opening(plan)*D(".40"),"allocation_budget")
    result={"kind":POLICY["kind"],"epoch_sha256":epoch,"at":now,"scope":"owner","mode":"paper",
        "book":quote.book.record(),"rules":{k:str(v) for k,v in rules.items()},
        "usd_gross":str(f.gross),"fee_usd":str(f.fee),"converted_usdt":str(f.quantity),
        "balances":[["kraken","USD",str(cash)],["gate","USDT",str(half)],["mexc","USDT",str(f.quantity-half)]],
        "note":"Virtual internal custody only; no real deposit, withdrawal or network fee assumed."}
    return result

def replay(db,epoch,plan,cash):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_initial_allocation'").fetchone():return cash
    row=db.execute("SELECT digest,receipt FROM native_initial_allocation WHERE id=1").fetchone()
    if not row:return cash
    digest,raw=row;r=json.loads(raw)
    require(fingerprint(r)==digest and r["epoch_sha256"]==epoch,"allocation_receipt_mismatch")
    b=r["book"]
    quote=NativeQuote(*CROSS,Book(*(D(b[k]) for k in ("bid","ask","bid_size","ask_size")),*(b[k] for k in ("bid_at","ask_at","received_at"))))
    require(body(epoch,plan,quote,r["rules"],r["at"])==r,"allocation_replay_mismatch")
    for raw, in db.execute("SELECT receipt FROM native_order_fills"):
        require(json.loads(raw)["at"]>=r["at"],"allocation_ordering")
    require(cash=={("kraken","USD"):opening(plan)},"allocation_original_cash")
    return {(v,c):D(a) for v,c,a in r["balances"]}

def allocate(executor,quote,rules,*,now=None):
    """Call only from the actual owner engine while holding its writer authority."""
    from paper_trading.native_epoch_execution import replay_integrity,minor
    with executor.transaction() as db:
        epoch,plan=executor.epoch(db)
        executor.verify_source(db,plan);replay_integrity(db,epoch,plan)
        db.execute(SCHEMA)
        old=db.execute("SELECT receipt FROM native_initial_allocation WHERE id=1").fetchone()
        if old:return {"status":"allocated","receipt":json.loads(old[0])}
        require(executor.operational and db.execute("SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()==(epoch,"owner"),"allocation_owner_only")
        require(not executor.control(db,epoch),"emergency_stop")
        require(not db.execute("SELECT 1 FROM native_order_fills LIMIT 1").fetchone()
             and not db.execute("SELECT 1 FROM native_positions LIMIT 1").fetchone()
             and not db.execute("SELECT 1 FROM native_order_tickets LIMIT 1").fetchone(),"allocation_requires_flat_untraded_campaign")
        require([(v,c,D(a)) for v,c,a in db.execute("SELECT * FROM native_cash")]==[("kraken","USD",opening(plan))],"allocation_existing_cash")
        at=executor.clock()
        r=body(epoch,plan,quote,rules,at)
        equity=sum(D(a)*(quote.book.bid if c=="USDT" else 1) for v,c,a in r["balances"])
        require(equity>=D("99"),"allocation_cost_limit")
        risk=executor.observe_risk(db,epoch,plan,opening(plan),at)
        from paper_trading.native_operational_risk import buy_veto
        require(not buy_veto(db,plan,risk,minor(opening(plan)),minor(equity,ROUND_FLOOR),0,at),"allocation_risk")
        db.execute("INSERT INTO native_initial_allocation VALUES(1,?,?)",(fingerprint(r),json.dumps(r,sort_keys=True)))
        for v,c,a in r["balances"]:
            db.execute("INSERT INTO native_cash VALUES(?,?,?) ON CONFLICT(venue,currency) DO UPDATE SET amount=excluded.amount",(v,c,a))
        replay_integrity(db,epoch,plan)
        return {"status":"allocated","receipt":r}

def maybe_allocate(authority,catalog):
    path=authority.directory/"native-venue-allocation-policy.json"
    try:config=json.loads(path.read_bytes())
    except (OSError,ValueError,TypeError):return {"status":"not_requested"}
    if config!=POLICY:return {"status":"invalid_policy"}
    from paper_trading import usd139
    with authority.executor.transaction(write=False) as db:
        if usd139.active(db):return {"status":"usd_on_demand"}
    with authority.executor.transaction(write=False) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='native_initial_allocation'").fetchone():
            r=db.execute("SELECT receipt FROM native_initial_allocation WHERE id=1").fetchone()
            if r:return {"status":"allocated","receipt":json.loads(r[0])}
        if db.execute("SELECT 1 FROM native_order_fills LIMIT 1").fetchone():return {"status":"blocked_existing_trades"}
    from paper_trading.native_l2_depth88 import fetch_l2
    now=authority.clock();row=catalog.lookup(CROSS[1],now)
    require(row is not None and row.get("manual_available") is True
         and (row["venue"],row["market_key"],row["base"],row["quote"])==CROSS
         and 0<=now-row["catalog_observed_at"]<21600,"allocation_cross_catalog")
    depth=fetch_l2(row,clock=authority.clock);at=authority.clock()
    quote=NativeQuote(*CROSS,depth.top(at))
    return allocate(authority.executor,quote,dict(lot_step=row["quantity_step"],min_quantity=row["min_quantity"],min_notional=row["min_quote"]))


def receipt(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_initial_allocation'").fetchone():return None
    r=db.execute("SELECT digest,receipt FROM native_initial_allocation WHERE id=1").fetchone()
    if not r:return None
    body=json.loads(r[1])
    require(fingerprint(body)==r[0],"allocation_receipt_mismatch")
    return body
