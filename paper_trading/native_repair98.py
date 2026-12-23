"""One explicit owner paper instruction to repair a below-minimum holding.

Runs only inside the native owner writer. Uses the ordinary manual preview,
authorization, execute and replay paths. No new capital, no automatic retry
after expiry, no synthetic fills. An ordinary trade is never called a repair.
"""
import json, time, re
from decimal import Decimal as D, ROUND_CEILING
from backend.identity import Denied
from paper_trading.native_currency import NativeInputError
from paper_trading.native_execution_depth import minimum_exit_quantity,dust_repair,l2_terms
from paper_trading.native_epoch_execution import qty_units
from paper_trading.native_cutover_preflight import fingerprint

def policy(directory):
    p=directory/"owner-paper-lot-repair98.json"
    try:r=json.loads(p.read_bytes())
    except (OSError,ValueError,TypeError):return None
    if not isinstance(r,dict) or set(r)!={"kind","epoch","market","request_id","expected_units","max_usd","expires"}:return None
    if (r["kind"]!="one_owner_requested_paper_minimum_repair" or not re.fullmatch(r"[a-f0-9]{64}",str(r["epoch"]))
        or r["market"]!="kraken:TELUSD" or not re.fullmatch(r"owner-repair-[a-zA-Z0-9_-]{8,50}",str(r["request_id"]))
        or type(r["expected_units"]) is not int or r["expected_units"]<=0
        or r["max_usd"]!="4.00" or type(r["expires"]) not in (int,float)):return None
    return r

def run(runtime):
    a=runtime.authority
    if not a.operational or a.scope!="owner":return {"status":"not_requested"}
    r=policy(a.directory)
    if not r:return {"status":"not_requested"}
    key=r["market"];req=r["request_id"]
    now=a.clock()
    with a.executor.transaction(write=False) as db:
        epoch,plan=a.executor.epoch(db)
        if epoch!=r["epoch"]:return {"status":"blocked","reason":"epoch_changed"}
        old=db.execute("SELECT digest,receipt FROM native_order_fills WHERE request_id=?",(req,)).fetchone()
        if old:
            fill=json.loads(old[1])
            if fingerprint(fill)!=old[0] or fill.get("origin")!="manual":raise NativeInputError("repair_receipt_mismatch")
            return {"status":"filled","receipt":fill}
        if now>=r["expires"]:return {"status":"expired"}
        if a.executor.control(db,epoch):return {"status":"blocked","reason":"emergency_stop"}
        position=db.execute("SELECT units,scale FROM native_positions WHERE market=? AND venue='kraken'",(key,)).fetchone()
        if not position or position[0]!=r["expected_units"]:
            return {"status":"blocked","reason":"inventory_changed"}
    try:
        row,q,depth,marks,fx,dm,fee,rules=runtime.manual_context(key)
        held=D(position[0])/position[1]
        floor=minimum_exit_quantity(q,fee,rules)
        if not 0<held<floor:return {"status":"not_needed"}
        step=D(str(rules["lot_step"]));price=q.book.ask*(1+fee.slippage)
        qty=max(D(str(rules["min_quantity"])),D(str(rules["min_notional"]))/price,
                (fee.minimum+fee.increment)/price,floor-held)
        qty=(qty/step).to_integral_value(rounding=ROUND_CEILING)*step
        with a.executor.transaction(write=False) as db:
            f,_=l2_terms(db,q,depth,"buy",qty,a.clock(),fee,**rules)
            if not dust_repair(db,q,depth,fee,rules,f,a.clock()):
                return {"status":"blocked","reason":"not_exact_minimum_repair"}
            if f.currency!="USD" or f.gross+f.fee>D(r["max_usd"]):
                return {"status":"blocked","reason":"owner_budget"}
        # Preview independently checks all current risk controls, including
        # observed session loss, projected net liquidation and concentration.
        p=runtime.manual_preview(key,"buy",str(qty))
        if p["currency"]!="USD" or D(p["gross"])+D(p["fee"])>D(r["max_usd"]):
            return {"status":"blocked","reason":"owner_budget"}
        if a.clock()>=r["expires"]:return {"status":"expired"}
        out=runtime.manual_execute(key,"buy",str(qty),req,p["quote_id"])
        return {"status":"filled","receipt":out}
    except (Denied,NativeInputError,OSError,ValueError,KeyError) as e:
        return {"status":"blocked","reason":getattr(e,"reason",type(e).__name__)}
