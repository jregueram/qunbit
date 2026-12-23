"""Owner-only empirical feedback. No transfer of funds, positions or synthetic labels."""
from decimal import Decimal as D
import json


def closed(rows):
    inventory = {}
    seen=set()
    for r in rows:
        f = r["fill"]
        key = (r["epoch_sha256"], f["market"])
        ident=(key[0],r.get("request_id"))
        if ident[1] and ident in seen:
            continue
        seen.add(ident)
        qty, cost, net, unit, mixed = inventory.get(key,(D(0),D(0),D(0),None,False))
        amount = D(f["quantity"])
        conversion = r.get("usd_conversion")
        basis=(f["currency"],bool(conversion),f["base"])
        mixed |= (r.get("origin") == "manual" or f["currency"] not in ("USD","USDT","EUR")
                  or unit not in (None,basis) or amount<=0 or f["side"] not in ("buy","sell"))
        if f["side"] == "buy":
            qty += amount
            cost += -D(conversion["delta_usd"]) if conversion else D(f["gross"])+D(f["fee"])
        else:
            qty -= amount
            net += D(conversion["delta_usd"]) if conversion else D(f["gross"])-D(f["fee"])
            mixed |= qty < 0
            if qty == 0 and cost > 0 and not mixed:
                yield dict(at=r["at"],market=f["market"],base=f["base"],currency="USD" if conversion else f["currency"],
                           net=str(net-cost),fraction=float(net/cost-1),epoch=key[0])
                cost = net = D(0)
        if qty==0:
            inventory.pop(key,None)
        else:
            inventory[key] = qty,cost,net,basis,mixed


def feedback(rows,market,base,now):
    recent = sorted((x for x in rows if x["base"]==base and 0<now-x["at"]<=86400),
                    key=lambda x:x["at"])[-12:]
    scores = [0,0]
    for x in recent:
        i = int(x["market"]!=market)
        scores[i]=max(0,min(4,scores[i]+(1 if x["fraction"]<0 else -1 if x["fraction"]>0 else 0)))
    return dict(local_losses=scores[0],other_losses=scores[1],samples=len(recent),
                local_samples=sum(x["market"]==market for x in recent),
                size_factor=max(.5,1-.10*scores[0]-.05*scores[1]))


def read(db,directory,epoch,market,base,now):
    # Archives are evidence only. Reconstruct closed lots for this epoch from
    # committed receipts. Include peers only in the same settlement currency.
    rows=list(closed(json.loads(r[0]) for r in db.execute(
        """SELECT receipt FROM native_order_fills WHERE json_extract(receipt,'$.fill.base')=?
        AND json_extract(receipt,'$.epoch_sha256')=? AND json_extract(receipt,'$.at')<?
        ORDER BY rowid""",(base,epoch,now))))
    currency=next((x["currency"] for x in reversed(rows) if x["market"]==market),"USD")
    current=[x for x in rows if x["currency"]==currency]
    fresh=feedback(current,market,base,now)
    if currency!="USD":return fresh
    from paper_trading.native_epoch_execution import NativeEpochExecutor
    active,plan=NativeEpochExecutor.epoch(db)
    if active!=epoch:raise ValueError("feedback_epoch_mismatch")
    prior=[x for x in plan.get("recent_closed32",[]) if x["currency"]=="USD"
           and x["base"]==base and x["epoch"]!=epoch and x["at"]<=plan["at"] and 0<now-x["at"]<=86400]
    if not prior:return fresh
    merged=feedback(prior+current,market,base,now)
    # A rollover may only tighten sizing. Positive old outcomes cannot
    # erase a reduction earned by the current paper portfolio.
    return merged if merged["size_factor"]<=fresh["size_factor"] else fresh
