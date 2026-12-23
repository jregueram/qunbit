"""Indicative, read-only portfolio denominations. Never an executable FX quote."""
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
import math
from paper_trading.v2_market import stamp
from paper_trading.v2_stream import PUBLIC_SOURCES

CURRENCIES=("USD","USDT","CHF","EUR")
MAX_AGE=90
def number(x,positive=False):
    if isinstance(x,bool) or x is None:return None
    try:
        v=Decimal(str(x))
        return v if v.is_finite() and abs(v)<=Decimal("1e15") and (not positive or v>0) else None
    except (InvalidOperation,ValueError,TypeError):return None
def epoch(x):
    try:
        t=datetime.fromisoformat(x.replace("Z","+00:00")).timestamp() if isinstance(x,str) else float(x)
        return t if math.isfinite(t) and t>=0 else None
    except (ValueError,TypeError,OverflowError,OSError):return None
def midpoint(bid,ask):
    b,a=number(bid,True),number(ask,True)
    if b is None or a is None or a<b:return None
    return (a+b)/2
def quote(mid,at,source):
    return {"chf_per_unit":mid,"at":at,"source":source}
def fresh(at,now,limit=MAX_AGE):
    return at is not None and 0<=now-at<=limit
def core_rate(state,ccy,now):
    if state.get("source") not in PUBLIC_SOURCES:return None
    b=(state.get("books") or {}).get(ccy)
    if not isinstance(b,dict):return None
    stamps=[epoch(b.get(k)) for k in ("bid_at","ask_at")]+[epoch(state.get("asof"))]
    if not all(fresh(t,now,60) for t in stamps):return None
    m=midpoint(b.get("bid"),b.get("ask"))
    return quote(m,min(stamps),"Kraken "+ccy+"CHF · libro observado") if m is not None else None
def cached_rate(universe,key,base,counter,now):
    try:
        r=universe.lookup(key,now=now)
        if not isinstance(r,dict) or (r.get("venue"),r.get("market_key"),r.get("base"),r.get("quote"))!=("kraken",key,base,counter):return None
        a,b,e=epoch(r.get("source_at")),epoch(r.get("received_at")),epoch(r.get("expires_at"))
        if not fresh(a,now) or not fresh(b,now) or e is None or not now<e or a>b+2 or r.get("status")=="stale":return None
        m=midpoint(r.get("bid"),r.get("ask"))
        return quote(m,min(a,b),"Kraken "+base+"/"+counter+" · ticker indicativo") if m is not None else None
    except (AttributeError,TypeError,ValueError,OSError):return None
def member_core(market):
    """Only public core books; no access to the owner's account or balances."""
    if not market:return {}
    _,at,source,books=market
    return {"asof":stamp(at),"source":source,"books":{
        k:{"bid":str(b.bid),"ask":str(b.ask),"bid_at":stamp(b.bid_at),"ask_at":stamp(b.ask_at)}
        for k,b in books.items() if k in ("USD","EUR")
    }}
def portfolio_reference(state,universe,now,*,core=None):
    core=state if core is None else core
    usd=core_rate(core,"USD",now) or cached_rate(universe,"kraken:USDCHF","USD","CHF",now)
    eur=core_rate(core,"EUR",now) or cached_rate(universe,"kraken:EURCHF","EUR","CHF",now)
    # Prefer an actual USDT/USD quote, with USD/CHF from the same observation window.
    direct=cached_rate(universe,"kraken:USDTZUSD","USDT","USD",now)
    usdt=None; peg=None
    with localcontext() as ctx:
        ctx.prec=28
        if usd and direct and abs(usd["at"]-direct["at"])<=MAX_AGE:
            usdt=quote(usd["chf_per_unit"]*direct["chf_per_unit"],min(usd["at"],direct["at"]),
                       usd["source"]+" × "+direct["source"])
            peg={"usd_per_usdt":float(direct["chf_per_unit"]),"at":stamp(direct["at"]),"source":direct["source"]}
        else:
            usdt=cached_rate(universe,"kraken:USDTCHF","USDT","CHF",now)
            if usd and usdt and abs(usd["at"]-usdt["at"])<=MAX_AGE:
                peg={"usd_per_usdt":float(usdt["chf_per_unit"]/usd["chf_per_unit"]),
                     "at":stamp(min(usd["at"],usdt["at"])),"source":"Cruce observado USDTCHF / USDCHF"}
        rates={"USD":usd,"USDT":usdt,"EUR":eur,"CHF":quote(Decimal(1),None,"Libro contable CHF")}
        values={}
        raw={k:number(state.get(k+"_chf")) for k in ("equity","cash","capital","pnl","fees")}
        raw["positions"]=raw["equity"]-raw["cash"] if raw["equity"] is not None and raw["cash"] is not None else None
        # A stale/missing member mark stays missing; do not synthesize equity.
        for ccy in CURRENCIES:
            r=rates[ccy]
            if r is None:
                values[ccy]={"available":False,"reason":"Sin cotización vigente"}
                continue
            d=r["chf_per_unit"]
            row={k:(float(v/d) if v is not None else None) for k,v in raw.items()}
            row.update(available=True,chf_per_unit=float(d),rate_at=stamp(r["at"]) if r["at"] is not None else None,
                       source=r["source"])
            values[ccy]=row
    return {"primary":"USD","secondary":"USDT","ledger":"CHF","kind":"indicative_current_fx",
            "valuation_asof":state.get("asof"),"valuation_fresh":state.get("valuation_fresh"),
            "values":values,"usdt_usd":peg}


def display_reference(reference):
    """Client valuation contract: no alternate denomination or implicit peg.

    A legacy amount can be reexpressed only with a fresh observed rate. The
    original currency, provenance and historical accounting remain in the
    old ledger. This contract does not authorize or settle an order.
    """
    raw=reference.get("values") or {}
    values={}
    for currency in ("USD","USDT"):
        item=raw.get(currency) or {}
        values[currency]={k:item.get(k) for k in ("equity","cash","capital","pnl","fees","positions","rate_at")}
        values[currency]["available"]=item.get("available") is True
    usd=raw.get("USD") or {}
    factor=number(usd.get("chf_per_unit"),True) if usd.get("available") is True else None
    return {"primary":"USD","secondary":"USDT","kind":"indicative_current_fx",
            "legacy_unit_to_usd":float(1/factor) if factor else None,
            "valuation_asof":reference.get("valuation_asof"),
            "valuation_fresh":reference.get("valuation_fresh"),
            "values":values,"usdt_usd":reference.get("usdt_usd"),
            "native_settlement":False,
            "history_kind":"current_fx_equivalent_not_historical_usd_return"}
