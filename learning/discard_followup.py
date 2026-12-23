"""Prospective five-minute paper probes. Never submits orders or writes to the portfolio."""
import json
import logging
import sqlite3
import time
from contextlib import closing
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from paper_trading.entry_fees import entry_reserve
from paper_trading.native_l2_depth88 import consume, fetch_l2
from paper_trading.v2_sizing import FEE, SLIPPAGE

from learning import cost_study, market_study

LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS probes(epoch TEXT, cycle INTEGER, market TEXT, decided REAL,
 due REAL, entry TEXT, state TEXT, measured REAL, outcome TEXT,
 PRIMARY KEY(epoch,cycle,market));
CREATE INDEX IF NOT EXISTS probes_due ON probes(epoch,state,due);
CREATE TABLE IF NOT EXISTS cursors(epoch TEXT PRIMARY KEY, cycle INTEGER);
""" + cost_study.SCHEMA

def eligible(result):
    return result.get('reason') == 'allocation_unchanged' and (result.get('forecast') or {}).get('target_fraction') == 0 or (
        result.get('status') == 'native_no_feasible_order' and result.get('side') != 'sell' and
        (result.get('side') == 'buy' or str(result.get('reason','')).startswith('entry_')))

def entry(row, book, result, at, *, policy=None, previous=None):
    from paper_trading.native_currency import FeePolicy, NativeInputError, NativeQuote
    from paper_trading.native_valuation import COST_VERSION, price_levels
    from paper_trading.v2_sizing import MIN_FEE_CENTS
    step = D(str(row['quantity_step']))
    qty = (D(10)/book.asks[0].price/step).to_integral_value(rounding=ROUND_FLOOR)*step
    # A ten-unit gross-notional research probe, not an authorization or budget.
    from paper_trading.native_fx124 import SOURCES
    basis = "ten_quote_units"
    if row["venue"] in ("alpaca_iex",*SOURCES) and qty<D(str(row["min_quantity"])):
        qty=D(str(row["min_quantity"]))
        basis="minimum_lot_hypothetical"
    rate = max(FEE, D(str(entry_reserve(row,settlement=row['quote'])[0][0]))/10000)
    limits = []
    if policy is None:
        policy = FeePolicy(rate, D(MIN_FEE_CENTS)/100, SLIPPAGE, D(".01"))
        limits.append("research_fee_policy")
    if previous is None:
        limits.append("prior_volume_unknown")
    if len(book.asks) == 1:
        limits.append("top_only")
    data = dict(at=at, size_basis=basis, quantity=str(qty), rate=str(policy.fraction),
                currency=row['quote'], seen=book.received, market=book.market, version=COST_VERSION,
                reason=result.get('reason'), signal=(result.get('forecast') or {}).get('input_digest'),
                minimum_fee=str(policy.minimum), slippage=str(policy.slippage), increment=str(policy.increment),
                rules=dict(lot_step=str(step),min_quantity=str(row["min_quantity"]),min_notional=str(row["min_quote"])),
                limitations=limits)
    try:
        if qty<=0 or qty<D(str(row['min_quantity'])): raise ValueError('min_quantity')
        q = NativeQuote(book.venue, book.market, book.base, book.currency, book.top(at))
        if (row.get("market_key", book.market), row["quote"], row["venue"], row["base"]) != (
                book.market, book.currency, book.venue, book.base):
            raise NativeInputError("native_market_mismatch")
        buy, parts = price_levels(q, "buy", qty, book.asks, at, policy, previous=previous, **data["rules"])
        data.update(cost=str(-buy.cash_delta),gross=str(buy.gross),fee=str(buy.fee),
                    levels=[dict(price=p["price"], quantity=p["quantity"], at=p["observed"]) for p in parts])
    except ValueError as exc:
        data['error']=str(exc)
    return data


def fee(gross,rate):
    from paper_trading.native_currency import FeePolicy
    from paper_trading.native_valuation import charge
    return charge(gross, FeePolicy(rate,D(".05"),SLIPPAGE,D(".01")))


AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_scan(epoch TEXT PRIMARY KEY, cycle INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS open_cycles(epoch TEXT,cycle INTEGER,PRIMARY KEY(epoch,cycle));
CREATE TABLE IF NOT EXISTS decision_cycles(epoch TEXT,cycle INTEGER,finished REAL,digest TEXT,
 candidates INTEGER,observed INTEGER,issue TEXT,PRIMARY KEY(epoch,cycle));
CREATE TABLE IF NOT EXISTS decision_events(epoch TEXT,cycle INTEGER,ordinal INTEGER,market TEXT,
 status TEXT,reason TEXT,digest TEXT,probe TEXT,request_id TEXT,ticket_id TEXT,
 PRIMARY KEY(epoch,cycle,ordinal));
CREATE TABLE IF NOT EXISTS watch_observations(epoch TEXT,cycle INTEGER,ordinal INTEGER,
 market TEXT,request_id TEXT,ticket_id TEXT,receipt_sha TEXT,decision_sha TEXT,
 PRIMARY KEY(epoch,cycle,ordinal));
CREATE TABLE IF NOT EXISTS additional_probes(epoch TEXT,cycle INTEGER,ordinal INTEGER,market TEXT,
 decided REAL,due REAL,entry TEXT,state TEXT,measured REAL,outcome TEXT,
 PRIMARY KEY(epoch,cycle,ordinal));
CREATE INDEX IF NOT EXISTS extra_due ON additional_probes(epoch,state,due);
CREATE VIEW IF NOT EXISTS observed_probes AS
 SELECT epoch,cycle,market,decided,due,entry,state,measured,outcome,0 AS extra FROM probes
 UNION ALL SELECT epoch,cycle,market,decided,due,entry,state,measured,outcome,ordinal+1 FROM additional_probes;
"""
SCHEMA += AUDIT_SCHEMA


def _digest(obj):
    import hashlib
    return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _schedule(db,epoch,idx,ordinal,event,first):
    if not eligible(event):
        return 'not_selected'
    market=event.get('market')
    data=event.get('discard_probe')
    if not market or not isinstance(data,dict) or type(data.get('at')) not in (int,float):
        return 'not_instrumented'
    at=data['at']
    if market not in first:
        first.add(market)
        old=db.execute('SELECT entry FROM probes WHERE epoch=? AND cycle=? AND market=?',
                       (epoch,idx,market)).fetchone()
        if not old:
            db.execute("INSERT INTO probes VALUES(?,?,?,?,?,?,'pending',NULL,NULL)",
                       (epoch,idx,market,at,at+300,json.dumps(data)))
            if data.get("cost128"):
                cost_study.schedule(db,epoch,idx,market,data)
            if data.get("market129"):
                market_study.schedule(db,epoch,idx,market,data)
            return 'primary'
        if _digest(json.loads(old[0]))==_digest(data):
            return 'legacy_match'
    # Secondary experiments use a per-market key. Do not overwrite or duplicate
    # their hypotheses. The five-minute observations have their own queue.
    db.execute("INSERT INTO additional_probes VALUES(?,?,?,?,?,?,?,'pending',NULL,NULL)",
               (epoch,idx,ordinal,market,at,at+300,json.dumps(data)))
    return 'additional_5m_only'


def ingest(src,db,epoch):
    # Independent watermark so legacy omissions remain discoverable. Readers of
    # the old cursor and the original nine-column table remain compatible.
    last=db.execute('SELECT cycle FROM event_scan WHERE epoch=?',(epoch,)).fetchone()
    pending=[r[0] for r in db.execute('SELECT cycle FROM open_cycles WHERE epoch=?',(epoch,))]
    rows=[]
    for i in range(0,len(pending),200):
        part=pending[i:i+200]
        rows.extend(src.execute("""SELECT id,finished,body FROM native_runtime_cycles
            WHERE epoch_sha=? AND finished IS NOT NULL AND id IN ("""+','.join('?'*len(part))+')',(epoch,*part)))
    rows.extend(src.execute("""SELECT id,finished,body FROM native_runtime_cycles
        WHERE epoch_sha=? AND id>? ORDER BY id LIMIT 200""",(epoch,last[0] if last else 0)))
    with db:
        for idx,finished,raw in rows:
            if finished is None:
                db.execute('INSERT INTO open_cycles VALUES(?,?)',(epoch,idx))
                continue
            db.execute('DELETE FROM open_cycles WHERE epoch=? AND cycle=?',(epoch,idx))
            try:
                body=json.loads(raw)
                if not isinstance(body,dict) or not isinstance(body.get('results',[]),list):
                    raise ValueError
            except (ValueError,TypeError):
                body={'error':'invalid_cycle_json'}
            events=body.get('results',[])
            count=body.get('candidates')
            db.execute('INSERT INTO decision_cycles VALUES(?,?,?,?,?,?,?)',
                (epoch,idx,finished,_digest(raw),count if type(count) is int else None,len(events),
                 body.get('error') or body.get('reason')))
            for ordinal,item in enumerate(body.get("not_evaluated",[]),1):
                db.execute("INSERT INTO decision_events VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (epoch,idx,-ordinal,item.get("market"),"not_evaluated",item.get("reason"),
                     _digest(item),"not_selected",None,None))
            watch=body.get("hp_exit_watch") or {}
            for ordinal,item in enumerate(watch.get("fills",[])):
                db.execute("INSERT INTO watch_observations VALUES(?,?,?,?,?,?,?,?)",
                    (epoch,idx,ordinal,item["market"],item["request_id"],item["ticket_id"],
                     item["receipt_sha"],item["decision_sha"]))
            first=set()
            for ordinal,event in enumerate(events):
                digest=_digest(event)
                if not isinstance(event,dict):
                    event={'status':'malformed_event'}
                probe=_schedule(db,epoch,idx,ordinal,event,first)
                receipt=event.get('receipt') or {}
                db.execute('INSERT INTO decision_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (epoch,idx,ordinal,event.get('market'),event.get('status') or 'unknown',
                     event.get('reason'),digest,probe,receipt.get('request_id'),receipt.get('ticket_id')))
        if rows:
            hi=max(x[0] for x in rows)
            db.execute("""INSERT INTO event_scan VALUES(?,?) ON CONFLICT(epoch)
                DO UPDATE SET cycle=max(cycle,excluded.cycle)""",(epoch,hi))
            completed=max((x[0] for x in rows if x[1] is not None),default=0)
            db.execute("""INSERT INTO cursors VALUES(?,?) ON CONFLICT(epoch)
                DO UPDATE SET cycle=max(cycle,excluded.cycle)""",(epoch,completed))


def proceeds(raw, rate):
    from paper_trading.native_currency import FeePolicy
    from paper_trading.native_valuation import amounts
    _, gross, charge = amounts("sell",raw,FeePolicy(rate,D(".05"),SLIPPAGE,D(".01")))
    return gross-charge


def measure(row,entry_data,due,*,policy=None,previous=None):
    from paper_trading.native_currency import FeePolicy, NativeInputError, decimal
    from paper_trading.native_valuation import COST_VERSION, amounts, check_lot, consume_levels
    book=fetch_l2(row)
    now=time.time()
    if not due<=book.received<=now<=due+30 or not due<=book.bids[0].at<=now:raise ValueError('book_outside_horizon')
    book.validate(now)
    if entry_data.get("market", book.market) != book.market or entry_data.get("currency", book.currency) != book.currency:
        raise ValueError("native_market_mismatch")
    limits=set(entry_data.get("limitations", []))
    if previous is None:
        limits.add("prior_volume_unknown")
    if len(book.bids) == 1:
        limits.add("top_only")
    if book.currency != "USD":
        limits.add("fx_unavailable")
    outcome=dict(bid=str(book.bids[0].price),received=book.received,
                 bids=[[str(l.price),str(l.quantity),l.at] for l in book.bids],
                 version=COST_VERSION, currency=book.currency, net_profit_usd=None,
                 inventory_quantity="0", inventory_risk=False, limitations=sorted(limits))
    if 'cost' not in entry_data:return 'entry_unavailable',outcome
    qty=decimal(entry_data['quantity'], positive=True)
    outcome.update(inventory_quantity=str(qty),inventory_risk=True)
    try:
        raw,parts=consume_levels("sell",qty,book.bids,now,previous=previous)
    except NativeInputError as exc:
        outcome['error']=exc.reason
        return 'exit_depth_unavailable',outcome
    levels=[dict(price=p["price"],quantity=p["quantity"],at=p["observed"]) for p in parts]
    if any(not due<=v['at']<=book.received for v in levels):raise ValueError('depth_before_horizon')
    outcome.update(quantity=str(qty),levels=levels,vwap=str(raw/qty))
    if policy is None:
        limits.add("exit_fee_policy_unverified")
        rate = decimal(entry_data['rate'])
        if all(k in row for k in ("venue", "base", "quote")):
            rate = max(FEE, D(str(entry_reserve(row,settlement=row["quote"])[0][0]))/10000)
        policy = FeePolicy(rate,decimal(entry_data.get("minimum_fee",".05")),
                           decimal(entry_data.get("slippage",SLIPPAGE)),decimal(entry_data.get("increment",".01")))
    try:
        if "min_quantity" in row and "quantity_step" in row:
            check_lot(qty, row["quantity_step"], row["min_quantity"])
        else:
            limits.add("lot_rules_unverified")
        if not row.get("min_quote"):
            raise NativeInputError("missing_min_notional")
        _,gross,commission = amounts("sell",raw,policy,min_notional=decimal(row["min_quote"],positive=True))
    except NativeInputError as exc:
        outcome.update(error=exc.reason,limitations=sorted(limits))
        return 'exit_below_minimum',outcome
    net = gross-commission-decimal(entry_data["cost"],positive=True)
    outcome.update(net_profit=str(net), net_profit_quote=str(net), gross=str(gross), fee=str(commission),
                   cash_delta=str(gross-commission), inventory_quantity="0", inventory_risk=False,
                   limitations=sorted(limits))
    if not limits and entry_data.get("version")==COST_VERSION:
        outcome["net_profit_usd"]=str(net)
    return 'measured',outcome


def close_overdue(src,db,epoch,now):
    # No prices are manufactured for a closed campaign. Preserve any error evidence.
    if src.execute("SELECT plan_sha FROM native_epoch WHERE id=1").fetchone()!=(epoch,):
        return
    with db:
        db.execute("""UPDATE probes SET state='expired',
            outcome=coalesce(outcome,?) WHERE epoch<>? AND state='pending' AND due+30<?""",
            (json.dumps({"error":"campaign_ended"}),epoch,now))
        db.execute("""UPDATE additional_probes SET state='expired',
            outcome=coalesce(outcome,?) WHERE epoch<>? AND state='pending' AND due+30<?""",
            (json.dumps({"error":"campaign_ended"}),epoch,now))


def reference(universe,authority,market,now):
    from paper_trading import native_fx124 as fx, native_iex as iex
    venue=market.partition(":")[0]
    if venue==iex.VENUE:
        return iex.eligible(authority,now).get(market)
    if venue in fx.SOURCES:
        return fx.eligible(authority,now).get(market)
    return universe.native_reference(market,now)


def longer(db,epoch,universe,authority):
    def snapshot(market):
        row=reference(universe,authority,market,time.time())
        if not row:
            raise ValueError("catalog_unavailable")
        return fetch_l2(row)
    cost_study.tick(db,epoch,time.time(),snapshot,time.time,dispatch=True)


def due_jobs(db,epoch,now):
    return db.execute("""SELECT cycle,market,due,entry,outcome,extra FROM observed_probes
        WHERE epoch=? AND state='pending' AND due<=?
          AND (measured IS NULL OR measured<=? OR due<?)
        ORDER BY due,cycle,market,extra LIMIT 4""",(epoch,now,now-1,now-30)).fetchall()


def ready(db,epoch,now):
    return [job[:5] for job in due_jobs(db,epoch,now)]


def record(db,epoch,job,state,measured,outcome):
    cycle,market,_,_,_,extra=job
    if state in ('pending','expired'):
        entry_data=json.loads(job[3])
        if entry_data.get('cost') and entry_data.get('quantity'):
            outcome=dict(outcome,inventory_quantity=entry_data['quantity'],
                         inventory_risk=True,net_profit_usd=None)
    values=(state,measured,json.dumps(outcome),epoch,cycle,market)
    if extra:
        db.execute("""UPDATE additional_probes SET state=?,measured=?,outcome=?
            WHERE epoch=? AND cycle=? AND market=? AND ordinal=? AND state='pending'""",(*values,extra-1))
    else:
        db.execute("""UPDATE probes SET state=?,measured=?,outcome=?
            WHERE epoch=? AND cycle=? AND market=? AND state='pending'""",values)


def run(directory,epoch,universe,stop,authority=None):
    root=Path(directory)
    with closing(sqlite3.connect((root/'paper_v2.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(root/'discard-followup.sqlite3',timeout=5)) as db:
        db.executescript(SCHEMA)
        next_report=0
        cleanup=True
        while not stop.is_set():
            busy=False
            try:
                if cleanup:
                    close_overdue(src,db,epoch,time.time())
                    cleanup=False
                ingest(src,db,epoch)
                longer(db,epoch,universe,authority)
                jobs=due_jobs(db,epoch,time.time())
                busy=len(jobs)==4
                for job in jobs:
                    cycle,m,due,data,prior,_=job
                    if stop.is_set():break
                    try:
                        if time.time()>due+30:
                            state,outcome='expired',json.loads(prior) if prior else {'error':'missed_deadline'}
                        else:
                            row=reference(universe,authority,m,time.time())
                            if not row:raise ValueError('catalog_unavailable')
                            state,outcome=measure(row,json.loads(data),due)
                    except (OSError,ValueError,KeyError,ArithmeticError) as exc:
                        state,outcome='pending',{'error':str(exc)[:180]}
                    with db:
                        record(db,epoch,job,state,time.time(),outcome)
                if time.monotonic() >= next_report:
                    from learning import intraday_report
                    next_report=time.monotonic()+intraday_report.REFRESH
                    try:
                        intraday_report.refresh(root,db,epoch,time.time())
                    except Exception:
                        LOG.exception("Intraday shadow report deferred")
            except Exception:
                LOG.exception('Five-minute paper observer deferred')
            stop.wait(.1 if busy else 1)
