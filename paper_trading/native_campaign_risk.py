"""USD risk-only continuity of the 100 CHF legacy paper campaign.

Opening remaining cost bases are converted once at the sealed cutover rate.
Historical amounts and realized results are never re-labelled. Every new
USDT acquisition carries the observed USD ask used for its risk cost.
"""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal as D, ROUND_CEILING
import json
from paper_trading.native_currency import NativeInputError,NativeQuote,decimal,usd_liquidation_value
from paper_trading.native_cutover_preflight import fingerprint,reconcile
from paper_trading.v2_market import Book,SCALE

def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def minor(x):
    return int((x*100).to_integral_value(rounding=ROUND_CEILING))

def acquisition_cost(fill,fx,now):
    gross=fill.gross+fill.fee
    if fill.currency=="USD":return {"cost_usd":str(gross)}
    if fill.currency=="EUR":require(fx is not None and (fx.venue,fx.market)==("kraken","kraken:ZEURZUSD"),"native_cost_fx_missing")
    require(fill.currency in ("USDT","EUR") and fx is not None and (fx.base,fx.currency)==(fill.currency,"USD"),"native_cost_fx_missing")
    fx.validate(now)
    return dict(cost_usd=str(gross*fx.book.ask),cost_fx=dict(venue=fx.venue,market=fx.market,base=fx.base,
                currency=fx.currency,book=fx.book.record()))

def verified_cost(r):
    f=r["fill"];require(f["side"]=="buy","native_cost_receipt_mismatch")
    gross=decimal(f["gross"],positive=True)+decimal(f["fee"])
    if f["currency"]=="USD":
        require("cost_fx" not in r and decimal(r["cost_usd"])==gross,"native_cost_receipt_mismatch")
        return gross
    require(f["currency"] in ("USDT","EUR") and "cost_fx" in r,"native_cost_fx_missing")
    x=r["cost_fx"];b=x["book"]
    fx=NativeQuote(x["venue"],x["market"],x["base"],x["currency"],Book(
        *(D(b[k]) for k in ("bid","ask","bid_size","ask_size")),*(b[k] for k in ("bid_at","ask_at","received_at"))))
    if f["currency"]=="EUR":require((fx.venue,fx.market)==("kraken","kraken:ZEURZUSD"),"native_cost_fx_missing")
    require((fx.base,fx.currency)==(f["currency"],"USD"),"native_cost_fx_missing")
    fx.validate(r["at"])
    result=gross*fx.book.ask
    if "usd_conversion" in r:
        from paper_trading import usd139
        result=-D(usd139.convert(f["currency"],-gross,fx,r["at"])["delta_usd"])
    require(decimal(r["cost_usd"])==result,"native_cost_receipt_mismatch")
    return result

def historical_basis(source,plan):
    if plan.get("kind")=="native_owner_fresh_paper_v1":
        require(not plan["positions"] and plan["reset_event"]["previous_inventory"]==reconcile(source)["positions"],
                "fresh_campaign_basis_mismatch")
        return {}
    rows=reconcile(source)["positions"]
    keys={p["legacy_asset"]:p["market_key"] for p in rows}
    initial={p["market_key"]:(p["base"],p["units"]) for p in plan["positions"]}
    require(None not in keys.values() and set(keys.values())==set(initial),"native_basis_mapping")
    balances=defaultdict(lambda:(0,D(0)))
    def instant(v):
        if isinstance(v,(float,int)):return float(v)
        return datetime.fromisoformat(v).timestamp() if v else 0
    events=[]
    for f in source["funding"]:
        if f["asset"] in keys:events.append((instant(f.get("at")),0,str(f["id"]),f["asset"],"buy",f["units"],D(f["value_cents"])))
    for i,table,field,ident in ((1,"fills","asset","id"),(2,"market_fills","wallet_asset","request_id")):
        for f in source[table]:
            if f[field] in keys:
                events.append((instant(f.get("at")),i,str(f[ident]),f[field],f["side"],f["units"],D(f["gross"]+f["fee"])))
    for at,route,ident,key,side,units,cost in sorted(events):
        n,basis=balances[key]
        if side=="buy":balances[key]=(n+units,basis+cost)
        else:
            require(0<units<=n,"native_basis_history")
            balances[key]=(n-units,basis*D(n-units)/n)
    anchor=decimal(plan["legacy_cash_conversion"]["book"]["bid"],positive=True)
    output={}
    for key,m in keys.items():
        units,cost=balances[key]
        require(units==initial[m][1],"native_basis_history")
        output[m]=(units,cost/100/anchor)
    return output

def position_bases(db,plan,*,source=None):
    """Remaining USD acquisition basis from immutable source and native fills."""
    if source is None:
        row=db.execute("SELECT source_json FROM native_epoch WHERE id=1").fetchone()
        source=json.loads(row[0]);require(fingerprint(source)==plan["source_sha256"],"native_basis_source")
    basis=historical_basis(source,plan)
    for digest,raw in db.execute("SELECT digest,receipt FROM native_order_fills ORDER BY rowid"):
        r=json.loads(raw);require(fingerprint(r)==digest,"native_receipt_mismatch")
        f=r["fill"];m=f["market"];qty=decimal(f["quantity"],positive=True)*SCALE
        require(qty==int(qty),"native_basis_precision");u=int(qty)
        n,cost=basis.get(m,(0,D(0)))
        if f["side"]=="buy":
            # Historic USD-only rehearsal receipts remain verifiable; never
            # invent a USD equivalent for an old USDT fill without a cross.
            added=verified_cost(r) if "cost_usd" in r else (
                decimal(f["gross"])+decimal(f["fee"]) if f["currency"]=="USD" else None)
            require(added is not None,"native_cost_fx_missing")
            basis[m]=(n+u,cost+added)
        else:
            require(0<u<=n,"native_basis_history")
            basis[m]=(n-u,cost*D(n-u)/n)
    return basis

def remaining_basis_usd(db,plan,venue,market,units):
    basis=position_bases(db,plan)
    n,cost=basis.get(market,(0,D(0)))
    row=db.execute("SELECT units,scale FROM native_positions WHERE venue=? AND market=?",(venue,market)).fetchone()
    require(row==(units,SCALE) and n==units and n>0 and cost>0,"native_basis_inventory")
    return cost

def model_sized_campaign(plan):
    """The native USD paper bot sizes from its target and funded venue cash."""
    return plan.get("kind") == "native_owner_fresh_paper_v1"


def check_campaign(db,plan,marks,fx,fill,equity_minor,now,*,manual=False):
    row=db.execute("SELECT source_json FROM native_epoch WHERE id=1").fetchone()
    source=json.loads(row[0]);require(fingerprint(source)==plan["source_sha256"],"native_basis_source")
    if plan.get("kind")!="native_owner_fresh_paper_v1" and not any(
            f["id"]=="genesis" and f["asset"]=="CHF" and f["value_cents"]==10000 for f in source["funding"]):return
    basis=position_bases(db,plan,source=source)
    bases=defaultdict(int);venues=defaultdict(int);actual={}
    for v,m,b,ccy,u,scale in db.execute("SELECT venue,market,base,currency,units,scale FROM native_positions"):
        n,cost=basis.get(m,(0,D(0)))
        require(n==u and scale==SCALE,"native_basis_inventory")
        q=marks.get((v,m))
        require(q is not None and (q.venue,q.market,q.base,q.currency)==(v,m,b,ccy),"native_mark_missing")
        q.validate(now)
        from paper_trading.native_eur124 import cross
        marked=usd_liquidation_value(D(u)/SCALE*q.book.mid,ccy,now,cross(ccy,marks,fx))
        exposure=minor(max(cost,marked));bases[b.upper()]+=exposure;venues[v]+=exposure;actual[m]=u
    require({m:n for m,(n,_) in basis.items() if n}==actual,"native_basis_inventory")
    from paper_trading.native_eur124 import cross
    spend=minor(D(acquisition_cost(fill,cross(fill.currency,marks,fx),now)["cost_usd"]))
    if model_sized_campaign(plan) and not manual:
        return
    require(spend+bases[fill.base.upper()]<=equity_minor*15//100,"campaign_asset_limit")
    require(spend+venues[fill.venue]<=equity_minor*35//100,"campaign_venue_limit")
