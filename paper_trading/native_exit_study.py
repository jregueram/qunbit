"""Prospective full-position exit study, valued on executable depth."""
from decimal import Decimal as D
from paper_trading.native_campaign_risk import remaining_basis_usd
from paper_trading.native_currency import NativeInputError, usd_liquidation_value
from paper_trading.native_execution_depth import l2_terms
from paper_trading.v2_market import SCALE


def sample(db, epoch, plan, q, depth, held, policy, row, now, fx):
    receipt = db.execute("""SELECT request_id FROM native_order_fills
        WHERE json_extract(receipt,'$.epoch_sha256')=? AND json_extract(receipt,'$.fill.market')=?
        ORDER BY rowid DESC LIMIT 1""", (epoch,q.market)).fetchone()
    if not receipt:
        return
    from paper_trading import usd139
    try:
        fill,_ = l2_terms(db,q,depth,"sell",D(held)/SCALE,now,policy,lot_step=row["quantity_step"],
                          min_quantity=row["min_quantity"],min_notional=row["min_quote"])
        proceeds = (usd139.preview(db,fill,fx,now) if usd139.enabled(plan) and q.currency!="USD"
                    else usd_liquidation_value(fill.gross-fill.fee,q.currency,now,fx))
    except NativeInputError as exc:
        _persist(db,receipt[0],now,"unavailable",D(held)/SCALE,exc.reason,
                 dict(execution_authority=False, market=q.market, currency=q.currency, legs=[]))
        return
    basis = remaining_basis_usd(db,plan,q.venue,q.market,held)
    profit = proceeds-basis
    db.execute("""CREATE TABLE IF NOT EXISTS native_exit_study (
        receipt TEXT PRIMARY KEY,market TEXT, basis_usd TEXT, peak_profit_usd TEXT,
        last_profit_usd TEXT, checked REAL, triggered REAL, trigger_profit_usd TEXT)""")
    prior = db.execute("SELECT peak_profit_usd,checked FROM native_exit_study WHERE receipt=?",receipt).fetchone()
    if prior and now<=prior[1]:
        if now==prior[1]:
            from paper_trading.native_position_protection import proof
            return proof(db,epoch,q.market,held,now)
        return
    # A cached bid cannot confirm itself, even when the wake-up is new.
    if prior and depth is not None and depth.bids[0].at<=prior[1]:
        return
    peak = max(profit,D(prior[0])) if prior else profit
    # Candidate only: arm at 2% net gain on the position and study the first
    # positive executable exit after surrendering half the observed gain.
    trigger = peak >= basis*D(".02") and 0 < profit <= peak/2
    db.execute("""INSERT INTO native_exit_study VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(receipt) DO UPDATE SET peak_profit_usd=excluded.peak_profit_usd,
        last_profit_usd=excluded.last_profit_usd,checked=excluded.checked,
        triggered=coalesce(triggered,excluded.triggered),
        trigger_profit_usd=coalesce(trigger_profit_usd,excluded.trigger_profit_usd)""",
        (receipt[0],q.market,str(basis),str(peak),str(profit),now,
         now if trigger else None,str(profit) if trigger else None))

    db.execute("""CREATE TABLE IF NOT EXISTS native_exit_marks (
        receipt TEXT, checked REAL, units INTEGER, basis_usd TEXT, profit_usd TEXT, peak_usd TEXT,
        PRIMARY KEY(receipt,checked))""")
    db.execute("INSERT OR IGNORE INTO native_exit_marks VALUES(?,?,?,?,?,?)",
               (receipt[0],now,held,str(basis),str(profit),str(peak)))
    _split(db,receipt[0],plan,q,depth,D(held)/SCALE,basis,policy,row,now,fx)
    from paper_trading.native_position_protection import proof
    return proof(db,epoch,q.market,held,now)

SPLIT_VERSION = "native_split_usd_v2"


def _persist(db, rid, now, status, remaining, reason, payload):
    # The old four-column table is append-only. Unversioned history cannot
    # prove that the two FX commissions or depth constraints were applied.
    import json
    db.execute("""CREATE TABLE IF NOT EXISTS native_exit_split_evidence(
        receipt TEXT, checked REAL, version TEXT, status TEXT, residual_quantity TEXT,
        reason TEXT, payload TEXT, PRIMARY KEY(receipt,checked))""")
    db.execute("INSERT OR IGNORE INTO native_exit_split_evidence VALUES(?,?,?,?,?,?,?)",
               (rid,now,SPLIT_VERSION,status,str(remaining),reason,
                json.dumps(payload,allow_nan=False,separators=(",",":"))))


def _split(db, rid, plan, q, depth, qty, basis, policy, row, now, fx):
    import sqlite3
    from paper_trading import usd139
    from paper_trading.native_execution_depth import reserve

    step = D(str(row["quantity_step"]))
    half = (qty/step//2)*step
    values = [None, None]
    rules = dict(lot_step=str(step), min_quantity=str(row["min_quantity"]),
                 min_notional=str(row["min_quote"]))
    payload = dict(execution_authority=False, currency=q.currency, market=q.market,
                   venue=q.venue, basis_usd=str(basis), quantity=str(qty), rules=rules, legs=[])
    remaining, reason = qty, None
    db.execute("SAVEPOINT exit_split")
    try:
        if half < D(rules["min_quantity"]):
            raise NativeInputError("min_lot")
        if depth is None or len(depth.bids) < 2:
            raise NativeInputError("top_only")
        if q.currency != "USD" and not usd139.enabled(plan):
            raise NativeInputError("historical_fx_mark_only")
        payload["policy"] = {k:str(getattr(policy,k)) for k in ("fraction","minimum","slippage","increment")}
        payload["base"] = q.base
        first_basis = basis*half/qty
        for i,(part, allocated) in enumerate(((half,first_basis),(qty-half,basis-first_basis))):
            sale, levels = l2_terms(db,q,depth,"sell",part,now,policy,**rules)
            reserve(db,sale,levels)
            item = dict(quantity=str(part), levels=levels, basis_usd=str(allocated),
                        gross_quote=str(sale.gross), fee_quote=str(sale.fee))
            net = sale.cash_delta
            if q.currency != "USD":
                r = usd139.convert(q.currency,net,fx,now)
                prior = db.execute("""SELECT spent,observed FROM native_depth_usage
                     WHERE venue='kraken' AND market=? AND side=? AND price=?""",
                     (r["market"],r["side"],r["level"])).fetchone()
                usd139.reserve(db,r)
                item.update(conversion=r, fx_prior=list(prior) if prior else None)
                net = D(r["delta_usd"])
            values[i] = str(net-allocated)
            payload["legs"].append(dict(item,net_usd=str(net)))
            remaining -= part
    except NativeInputError as exc:
        reason = exc.reason
    except sqlite3.IntegrityError:
        reason = "split_reservation_integrity"
    finally:
        db.execute("ROLLBACK TO exit_split")
        db.execute("RELEASE exit_split")
    db.execute("""CREATE TABLE IF NOT EXISTS native_exit_split_marks(
        receipt TEXT,checked REAL,first_usd TEXT,rest_usd TEXT,PRIMARY KEY(receipt,checked))""")
    db.execute("INSERT OR IGNORE INTO native_exit_split_marks VALUES(?,?,?,?)",(rid,now,*values))
    status = "measured" if not remaining else "partial" if remaining < qty else "unavailable"
    _persist(db,rid,now,status,remaining,reason,payload)
