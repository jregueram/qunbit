"""One explicit owner paper treasury conversion, separate from strategy fills."""
from decimal import Decimal as D, ROUND_FLOOR
import json
from paper_trading.native_cash_allocation95 import terms,require
from paper_trading.native_currency import NativeQuote,FeePolicy,decimal
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.v2_market import Book

KEY=("kraken","kraken:ZEURZUSD")
USD=("kraken","USD")
EUR=("kraken","EUR")
RULES=dict(lot_step="0.00000001",min_quantity="4",min_notional="0.5")
SCHEMA="""CREATE TABLE IF NOT EXISTS native_eur_reserve(
 id INTEGER PRIMARY KEY CHECK(id=1),digest TEXT NOT NULL,receipt TEXT NOT NULL)"""


def receipt(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_eur_reserve' AND type='table'").fetchone():return
    row=db.execute("SELECT digest,receipt FROM native_eur_reserve WHERE id=1").fetchone()
    if row:
        r=json.loads(row[1])
        require(fingerprint(r)==row[0],"eur_receipt_mismatch")
        return r


def row(now):
    return dict(venue=KEY[0],market_key=KEY[1],market_id="ZEURZUSD",base="EUR",
        quote="USD",manual_available=True,quantity_step=RULES["lot_step"],
        min_quantity="4",min_quote="0.5",catalog_observed_at=now)


def mark(amount,marks,now):
    q=(marks or {}).get(KEY)
    require(q and (q.venue,q.market,q.base,q.currency)==(*KEY,"EUR","USD"),"native_mark_missing")
    q.validate(now)
    return decimal(amount)*q.book.bid


def calculate(epoch,plan,book,now,count):
    policy=FeePolicy(D(".002"),D(plan["fee_minima"]["USD"]),D(".0005"),D(".01"))
    q=NativeQuote(*KEY,"EUR","USD",book)
    q.validate(now)
    require(0<=now-min(book.ask_at,book.bid_at)<30 and now>=plan["at"]
            and (book.ask-book.bid)/book.mid<=D(".005"),"eur_quote_risk")
    f=terms(q,policy,RULES,D(400),now)
    require(f.gross+f.fee==400 and f.quantity*book.bid>=396,"eur_budget_or_cost")
    return dict(kind="owner_paper_eur_124",epoch=epoch,at=now,after_fills=count,
                book=book.record(),gross_usd=str(f.gross),fee_usd=str(f.fee),
                debit_usd="400.00",eur=str(f.quantity),source=KEY[1])


def replay(r,epoch,plan,cash,depth):
    b=r["book"]
    book=Book(*(D(b[k]) for k in ("bid","ask","bid_size","ask_size")),
              *(b[k] for k in ("bid_at","ask_at","received_at")))
    require(r==calculate(epoch,plan,book,r["at"],r["after_fills"]),"eur_replay")
    cash[USD]-=D(r["debit_usd"])
    require(cash[USD]>=0,"eur_funds")
    k=(*KEY,"buy",format(book.ask.normalize(),"f"))
    spent,at=depth.get(k,(D(0),0))
    require(spent+D(r["eur"])<=book.ask_size and at<=book.ask_at,"eur_depth")
    depth[k]=(spent+D(r["eur"]),book.ask_at)


def apply(executor,expected,book,marks,fx,depth_marks):
    from paper_trading.native_epoch_execution import replay_integrity,minor
    from paper_trading.native_execution_depth import reserve,l2_terms,liquidation_equity
    from paper_trading.native_operational_risk import buy_veto
    with executor.transaction() as db:
        epoch,plan=executor.epoch(db)
        require(epoch==expected and executor.operational and db.execute(
            "SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()==(epoch,"owner"),
            "eur_owner_only")
        executor.verify_source(db,plan)
        replay_integrity(db,epoch,plan)
        if receipt(db):return receipt(db)
        now=executor.clock()
        require(not executor.control(db,epoch),"emergency_stop")
        require(not db.execute("SELECT 1 FROM native_positions WHERE units>0").fetchone()
                and not db.execute("SELECT 1 FROM native_order_tickets WHERE used=0 AND expires>?",(now,)).fetchone(),
                "eur_active_risk")
        available=D(db.execute("SELECT amount FROM native_cash WHERE venue=? AND currency=?",USD).fetchone()[0])
        require(available>=400,"eur_insufficient_usd")
        count=db.execute("SELECT count(*) FROM native_order_fills").fetchone()[0]
        r=calculate(epoch,plan,book.top(now),now,count)
        q=NativeQuote(*KEY,"EUR","USD",book.top(now))
        policy=FeePolicy(D(".002"),D(plan["fee_minima"]["USD"]),D(".0005"),D(".01"))
        fill,parts=l2_terms(db,q,book,"buy",r["eur"],now,policy,**RULES)
        require(len(parts)==1 and fill.cash_delta==-400,"eur_unmatched_depth")
        before,_=executor._valuation(db,marks,now,fx)
        risk=executor.observe_risk(db,epoch,plan,before,now)
        reserve(db,fill,parts)
        db.execute(SCHEMA)
        db.execute("INSERT INTO native_eur_reserve VALUES(1,?,?)",(fingerprint(r),json.dumps(r,sort_keys=True)))
        db.execute("UPDATE native_cash SET amount=? WHERE venue=? AND currency=?",(str(available-400),*USD))
        if wallet_enabled(db):
            db.execute("INSERT INTO native_cash VALUES('kraken','EUR',?)",(r["eur"],))
        else:enable_wallet(db,epoch)
        marks=dict(marks);marks[KEY]=q
        depth_marks=dict(depth_marks);depth_marks[KEY]=(book,policy,RULES)
        net=liquidation_equity(db,marks,depth_marks,now,fx,require_full=True)
        require(net>=before-10 and not buy_veto(db,plan,risk,minor(before),minor(net,ROUND_FLOOR),0,now),"eur_cost_or_risk")
        replay_integrity(db,epoch,plan)
        return r


def requested(authority,marks,fx,depth):
    from paper_trading.native_l2_depth88 import fetch_l2
    from paper_trading.kraken_snapshot97 import fetch_snapshot
    path=authority.directory/"owner-eur-124.json"
    if not path.is_file():return
    from paper_trading import usd139
    with authority.executor.transaction(write=False) as db:
        if usd139.active(db):return
    cmd=json.loads(path.read_bytes())
    epoch=authority.epoch_sha
    now=authority.clock()
    if cmd!={"epoch":epoch,"owner_paper_usd":400,"expires":cmd.get("expires")} or not now<cmd["expires"]<=now+900:return
    with authority.executor.transaction(write=False) as db:
        if receipt(db):return
    try:book=fetch_snapshot(row(now),clock=authority.clock)
    except (OSError,ValueError):book=fetch_l2(row(now),clock=authority.clock)
    result=apply(authority.executor,epoch,book,marks,fx,depth)
    path.replace(path.with_suffix(".completed"))
    return result


def cross(currency,marks,other):
    if currency!="EUR":return other
    q=(marks or {}).get(KEY)
    require(q and (q.venue,q.market,q.base,q.currency)==(*KEY,"EUR","USD"),"missing_eur_usd")
    return q


def wallet_enabled(db):
    ddl=db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='native_cash'").fetchone()
    return bool(ddl and "'EUR'" in ddl[0])


def enable_wallet(db,epoch):
    """Expand only the two known SQLite checks within the owner transaction."""
    r=receipt(db)
    from paper_trading import usd139
    if wallet_enabled(db) or (not r and not usd139.active(db)):return
    require(db.in_transaction and (not r or r["epoch"]==epoch) and db.execute(
        "SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()==(epoch,"owner"),"eur_owner_only")
    from paper_trading.native_epoch_rehearsal import SCHEMA
    for name,ddl in zip(("native_cash","native_positions"),SCHEMA[1:3]):
        old=db.execute("SELECT sql FROM sqlite_master WHERE name=? AND type='table'",(name,)).fetchone()
        require(old and old[0].split()==ddl.replace(" IF NOT EXISTS","").split(),"eur_unknown_schema")
        require(not db.execute("SELECT 1 FROM sqlite_master WHERE tbl_name=? AND type IN ('trigger','index') AND sql IS NOT NULL",
                               (name,)).fetchone(),"eur_schema_dependencies")
        new=name+"_eur125"
        db.execute(old[0].replace(name,new,1).replace("'USD','USDT'","'USD','USDT','EUR'"))
        db.execute(f"INSERT INTO {new} SELECT * FROM {name}")
        require(not db.execute(f"SELECT * FROM {name} EXCEPT SELECT * FROM {new}").fetchone(),"eur_schema_copy")
        db.execute(f"DROP TABLE {name}")
        db.execute(f"ALTER TABLE {new} RENAME TO {name}")
    require(wallet_enabled(db),"eur_schema_missing")
    if not r:return
    db.execute("INSERT INTO native_cash VALUES('kraken','EUR',?)",(r["eur"],))
