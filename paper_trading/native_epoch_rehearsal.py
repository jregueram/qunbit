"""Deterministic paper-only cash conversion and atomic native epoch rehearsal.

No production activation: this code is confined to a SQLite copy in the
candidate's evidence folder. The original ledger remains immutable.
"""
from contextlib import closing
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
import json
import sqlite3

from paper_trading.native_currency import NativeInputError, decimal
from paper_trading.native_cutover_preflight import fingerprint, reconcile, read_snapshot, snapshot_in_transaction
from paper_trading.v2_sizing import SLIPPAGE, paper_fee
from paper_trading.v2_market import SCALE

def require(condition, reason):
    if not condition:raise NativeInputError(reason)

def cash_conversion(receipt, row, cross, now, *, depth=None):
    """Use the existing paper fee policy and the actual observed ask and lot rules."""
    require(receipt["source_sha256"]==fingerprint(receipt["source"]),"source_digest_mismatch")
    summary=reconcile(receipt["source"])
    require(summary==receipt["reconciliation"],"reconciliation_mismatch")
    require((row.get("venue"),row.get("market_key"),row.get("base"),row.get("quote"))==
            (cross.venue,cross.market,"USD","CHF"),"cash_market_mismatch")
    require(cross.book.received_at is not None and cross.book.current(now),"stale_cutover_cross")
    seen=row.get("catalog_observed_at")
    require(type(seen) in (int,float) and 0<=now-seen<21600 and row.get("manual_available") is True,
            "stale_cutover_rules")
    step=decimal(row.get("quantity_step"),positive=True)
    min_qty=decimal(row.get("min_quantity"),positive=True)
    min_quote=decimal(row.get("min_quote"),positive=True)
    require(step*SCALE==int(step*SCALE),"unsupported_currency_precision")
    cash=summary["legacy_cash_minor"]
    if depth is not None:
        return cash_conversion_l2(receipt,row,cross,now,depth)
    price=cross.book.ask*(1+SLIPPAGE)
    def cost(lots):
        q=D(lots)*step
        gross=int((q*price*100).to_integral_value(rounding=ROUND_CEILING))
        return q,gross,paper_fee(gross,1) if gross else 0
    hi=int((D(cash)/100/price/step).to_integral_value(rounding=ROUND_FLOOR))
    lo=0
    while lo<hi:
        mid=(lo+hi+1)//2
        q,g,f=cost(mid)
        if g+f<=cash:lo=mid
        else:hi=mid-1
    q,g,f=cost(lo)
    residual=cash-g-f
    require(q>=min_qty and q*price>=min_quote,"cash_conversion_below_minimum")
    require(q<=cross.book.ask_size,"cash_depth_exceeded")
    # The last sub-lot residual must be disclosed, never silently carried as
    # native cash or discarded without being counted as a migration cost.
    require(0<=residual<=1,"cash_residual_exceeds_one_cent")
    return {"kind":"paper_conversion_v1","source_sha256":receipt["source_sha256"],
            "legacy_cash_minor":cash,"venue":cross.venue,"market":cross.market,
            "at":now,"received_usd":str(q),"usd_chf_price":str(price),
            "gross_chf":str(D(g)/100),"fee_chf":str(D(f)/100),
            "rounding_loss_chf":str(D(residual)/100),
            "book":cross.book.record(),"rules":{k:row[k] for k in
                ("quantity_step","min_quantity","min_quote","catalog_observed_at")}}

def cash_conversion_l2(receipt,row,cross,now,depth):
    from paper_trading.native_l2_depth88 import L2, fresh, consume
    require(isinstance(depth,L2) and (depth.venue,depth.market,depth.base,depth.currency)==
            (cross.venue,cross.market,"USD","CHF"),"cash_depth_identity_mismatch")
    require(depth.top(now)==cross.book,"cash_depth_top_mismatch")
    summary=reconcile(receipt["source"])
    require(receipt["source_sha256"]==fingerprint(receipt["source"]) and summary==receipt["reconciliation"],
            "source_digest_mismatch")
    require((row.get("venue"),row.get("market_key"),row.get("base"),row.get("quote"))==
            (cross.venue,cross.market,"USD","CHF"),"cash_market_mismatch")
    seen=row.get("catalog_observed_at")
    require(type(seen) in (float,int) and 0<=now-seen<21600 and row.get("manual_available") is True,
            "stale_cutover_rules")
    step=decimal(row.get("quantity_step"),positive=True)
    require(step*SCALE==int(step*SCALE),"unsupported_currency_precision")
    cap=D(0)
    for level in depth.asks:
        try:
            fresh(level.at,now)
        except NativeInputError:
            break
        cap+=level.quantity
    cash=summary["legacy_cash_minor"]
    def cost(lots):
        q=D(lots)*step
        if not q:return q,D(0),0,0,[]
        raw,parts=consume(depth,"buy",q,now)
        raw*=1+SLIPPAGE
        gross=int((raw*100).to_integral_value(rounding=ROUND_CEILING))
        return q,raw,gross,paper_fee(gross,1),parts
    lo=0
    hi=int((cap/step).to_integral_value(rounding=ROUND_FLOOR))
    while lo<hi:
        mid=(lo+hi+1)//2
        q,raw,g,f,parts=cost(mid)
        if g+f<=cash:lo=mid
        else:hi=mid-1
    q,raw,g,f,parts=cost(lo)
    require(q>=decimal(row["min_quantity"],positive=True) and raw>=decimal(row["min_quote"],positive=True),
            "cash_conversion_below_minimum")
    residual=cash-g-f
    require(0<=residual<=1,"cash_depth_or_residual_exceeded")
    return {"kind":"paper_conversion_l2_v1","source_sha256":receipt["source_sha256"],
            "legacy_cash_minor":cash,"venue":cross.venue,"market":cross.market,"at":now,
            "received_usd":str(q),"usd_chf_price":str(raw/q),"gross_chf":str(D(g)/100),
            "fee_chf":str(D(f)/100),"rounding_loss_chf":str(D(residual)/100),
            "book":cross.book.record(),"levels":parts,
            "rules":{k:row[k] for k in ("quantity_step","min_quantity","min_quote","catalog_observed_at")}}

SCHEMA=(
    """CREATE TABLE IF NOT EXISTS native_epoch(id INTEGER PRIMARY KEY CHECK(id=1),
         source_sha TEXT NOT NULL, plan_sha TEXT NOT NULL, source_json TEXT NOT NULL, plan_json TEXT NOT NULL,
         state TEXT NOT NULL CHECK(state IN ('rehearsal','operational_paper')))""",
    """CREATE TABLE IF NOT EXISTS native_cash(venue TEXT NOT NULL,currency TEXT NOT NULL CHECK(currency IN ('USD','USDT')),
         amount TEXT NOT NULL,PRIMARY KEY(venue,currency))""",
    """CREATE TABLE IF NOT EXISTS native_positions(venue TEXT NOT NULL,market TEXT NOT NULL,base TEXT NOT NULL,
         currency TEXT NOT NULL CHECK(currency IN ('USD','USDT')),units INTEGER NOT NULL CHECK(units>0),
         scale INTEGER NOT NULL CHECK(scale=100000000),PRIMARY KEY(venue,market))""",
)

FENCED_TABLES=("wallet","funding","portfolio","fills","market_fills","cycles","market_instruments")
FENCE_MESSAGE="native rehearsal: legacy write forbidden"

def fence_sql(table,action):
    return f"""CREATE TRIGGER native_fence_{table}_{action.lower()}
        BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT,'{FENCE_MESSAGE}'); END"""

def _normalized_sql(sql):
    return " ".join(sql.split()).rstrip(";")

def verify_legacy_fences(db):
    rows=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    for table in FENCED_TABLES:
        for action in ("INSERT","UPDATE","DELETE"):
            name="native_fence_"+table+"_"+action.lower()
            require(name in rows and _normalized_sql(rows[name])==_normalized_sql(fence_sql(table,action)),
                    "legacy_fence_missing_or_changed")

def install_rehearsal(path, receipt, plan):
    path=Path(path).resolve(strict=True)
    require(path.name=="paper_v2.sqlite3" and path.parent.name=="cutover-rehearsal88"
            and "qunbit-v02" not in path.parts,"rehearsal_path_required")
    return _install_epoch(path,receipt,plan)

def _install_epoch(path,receipt,plan,*,activation=None,clock=None):
    """Single transaction for the source fence, balances and explicit owner seal."""
    from paper_trading.native_owner_activation import operational_path,SCHEMA as ACT_SCHEMA,validate_activation
    state="operational_paper" if activation is not None else "rehearsal"
    if activation is not None:
        require(operational_path(path) and callable(clock),"owner_activation_path")
        require(activation.get("source_sha256")==receipt["source_sha256"] and
                activation.get("plan_sha256")==plan["plan_sha256"],"owner_activation_mismatch")
    fresh=plan["kind"]=="native_owner_fresh_paper_v1"
    require(plan["kind"]=="native_cutover_plan_not_activation_approval" or (fresh and activation is not None),"invalid_plan_kind")
    source=receipt["source"];source_sha=receipt["source_sha256"]
    require(fingerprint(source)==source_sha==plan["source_sha256"],"source_digest_mismatch")
    require(reconcile(source)==receipt["reconciliation"],"reconciliation_mismatch")
    body={k:v for k,v in plan.items() if k!="plan_sha256"}
    require(fingerprint(body)==plan["plan_sha256"],"plan_digest_mismatch")
    balances=plan["balances"];planned=plan["positions"]
    if fresh:
        capital=plan["reset_event"]["new_capital_usd"]
        require(capital in ("100.00","2000.00") and plan["equity_usd_liquidation"]==capital,"invalid_paper_capital")
        minor_cap=int(D(capital)*100)
        require(activation.get("owner_reset") is True
                and plan["reset_event"]=={"kind":"owner_requested_new_paper_campaign","new_capital_usd":capital,
                    "previous_inventory":receipt["reconciliation"]["positions"],
                    "previous_fill_count":receipt["reconciliation"]["fill_count"],
                    "previous_cash_minor":receipt["reconciliation"]["legacy_cash_minor"],
                    "simulated_sales":False,"history_retained":True}
                and not planned and balances==[{"venue":"kraken","currency":"USD","amount":capital}]
                and plan["equity_usd_bid_mark"]==capital
                and plan["risk"]["peak_usd_minor"]==minor_cap and plan["risk"]["day_open_usd_minor"]==minor_cap,
                "fresh_campaign_identity")
    else:
        require(plan["legacy_cash_conversion"].get("kind") in ("paper_conversion_v1","paper_conversion_l2_v1"),"explicit_conversion_required")
        positions={p["market_key"]:p for p in receipt["reconciliation"]["positions"]}
        require(len(planned)==len(positions) and {p["market"] for p in planned}==set(positions),"positions_changed")
        for p in planned:
            old=positions[p["market"]]
            require(p["base"]==old["base"] and p["units"]==old["units"] and p["scale"]==SCALE
                    and p["quote"] in ("USD","USDT") and p["market"].startswith(p["venue"]+":"),"position_mismatch")
        expected=[{"venue":plan["legacy_cash_conversion"]["venue"],"currency":"USD",
                   "amount":plan["legacy_cash_conversion"]["received_usd"]}]
        require(balances==expected,"unverified_cash_allocation")
    # Source comparison happens inside the same write transaction as the fence.
    with closing(sqlite3.connect(path,timeout=3,isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            current=snapshot_in_transaction(db)
            require(current["source_sha256"]==source_sha and current["source"]==source,"source_changed")
            for sql in SCHEMA:db.execute(sql)
            old=db.execute("SELECT source_sha,plan_sha,source_json,plan_json,state FROM native_epoch WHERE id=1").fetchone()
            rollover = plan.get("previous_owner_epoch")
            if rollover and old and old[1] != plan["plan_sha256"]:
                require(fresh and activation is not None, "owner_rollover_requires_activation")
                from paper_trading.native_campaign_rollover import clear_previous
                verify_legacy_fences(db)
                clear_previous(db, rollover, plan["previous_native_cycle"])
                old = None
            if old:
                require(old[:2]==(source_sha,plan["plan_sha256"]) and json.loads(old[2])==source
                        and json.loads(old[3])==plan and old[4]==state,"epoch_conflict")
                if activation is not None:validate_activation(db,source_sha,plan["plan_sha256"])
                # A genuine restart must reconcile the full native journal,
                # not compare current balances to the opening balances.
                from paper_trading.native_epoch_execution import SCHEMA as EXEC_SCHEMA, replay_integrity
                from paper_trading.native_order_lifecycle import SCHEMA as LIFE_SCHEMA
                for sql in EXEC_SCHEMA+LIFE_SCHEMA:db.execute(sql)
                verify_legacy_fences(db)
                replay_integrity(db,plan["plan_sha256"],plan)
                db.commit()
                return "already_operational" if activation is not None else "already_rehearsed"
            if activation is not None:
                require(0<=clock()-plan["at"]<=45,"owner_activation_expired")
                db.execute(ACT_SCHEMA)
                db.execute("INSERT INTO native_owner_activation VALUES(1,?,?)",
                           (json.dumps(activation,sort_keys=True),fingerprint(activation)))
                validate_activation(db,source_sha,plan["plan_sha256"])
            db.execute("INSERT INTO native_epoch VALUES(1,?,?,?,?,?)",
                       (source_sha,plan["plan_sha256"],json.dumps(source,sort_keys=True),json.dumps(plan,sort_keys=True),state))
            db.executemany("INSERT INTO native_cash VALUES(?,?,?)",
                           [(b["venue"],b["currency"],b["amount"]) for b in balances])
            db.executemany("INSERT INTO native_positions VALUES(?,?,?,?,?,?)",
                           [(p["venue"],p["market"],p["base"],p["quote"],p["units"],p["scale"]) for p in planned])
            # All legacy financial rows remain unchanged; a copy cannot silently
            # resume the old writer after rehearsal.
            for table in FENCED_TABLES:
                for action in ("INSERT","UPDATE","DELETE"):
                    if not rollover:
                        db.execute(fence_sql(table,action))
            verify_legacy_fences(db)
            require(snapshot_in_transaction(db)["source_sha256"]==source_sha,"legacy_history_changed")
            if activation is not None:
                from paper_trading.native_epoch_execution import SCHEMA as EXEC_SCHEMA, replay_integrity
                from paper_trading.native_order_lifecycle import SCHEMA as LIFE_SCHEMA
                for sql in EXEC_SCHEMA+LIFE_SCHEMA:db.execute(sql)
                db.execute("INSERT INTO native_control VALUES(1,?,?)",(plan["plan_sha256"],int(plan["risk"]["halted"])))
                replay_integrity(db,plan["plan_sha256"],plan)
                require(0<=clock()-plan["at"]<=55,"owner_activation_expired")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    require(read_snapshot(path)["source_sha256"]==source_sha,"legacy_history_changed")
    return "operational_paper" if activation is not None else "rehearsed"
