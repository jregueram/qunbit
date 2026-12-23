"""USD/USDT presentation of current paper balances, without redenominating the ledger.

The old accounting rows remain immutable as evidence. Historical USD points
are returned only if a contemporaneous, valid USD book is actually recorded.
This presentation is explicitly not native settlement or a transfer.
"""
from decimal import Decimal
import json,sqlite3
from backend.currency_reference import number,core_rate,portfolio_reference
from paper_trading.v2_market import stamp

def projection(state,ref):
    if state.get("native_portfolio"):
        return state["native_portfolio"]
    values=ref.get("values",{})
    usd=values.get("USD",{})
    peg=values.get("USDT",{})
    rate=number(usd.get("chf_per_unit"),True) if usd.get("available") else None
    def mark(value):
        amount=number(value)
        return float(amount/rate) if rate is not None and amount is not None else None
    positions=[]
    for b in state.get("balances",[]):
        if b.get("asset")=="CHF":continue
        positions.append(dict(asset=b.get("asset"),market=b.get("market_key") or b.get("asset"),
             quantity=b.get("quantity"),value_usd=mark(b.get("value_chf")),weight_pct=b.get("weight_pct")))
    return dict(kind="paper_display_usd_v1",reference="USD",crypto_reference="USDT",
                mode="paper",settlement_migrated=False,valuation_kind="indicative_current_fx",
                equity_usd=usd.get("equity"),cash_usd_mark=usd.get("cash"),
                capital_usd_mark=usd.get("capital"),pnl_usd_mark=usd.get("pnl"),
                fees_usd_mark=usd.get("fees"),positions_usd_mark=usd.get("positions"),
                equity_usdt_mark=peg.get("equity"),usdt_usd=ref.get("usdt_usd"),
                asof=state.get("asof"),rate_at=usd.get("rate_at"),
                valuation_fresh=bool(rate is not None and usd.get("equity") is not None),
                positions=positions)

def historical_usd_points(db,points):
    """Match exact recorded timestamps; never apply today's FX to old values."""
    out=[]
    by_time={float(t):v for t,v in points}
    if not by_time:return out
    keys=list(by_time)
    for i in range(0,len(keys),250):
        batch=keys[i:i+250]
        placeholders=",".join("?" for _ in batch)
        for t,source,raw in db.execute(
            "SELECT at,source,books FROM cycles WHERE at IN ("+placeholders+")",batch):
            try:
                books=json.loads(raw);q=books.get("USD")
                if not q:continue
                rate=core_rate(dict(source=source,asof=stamp(t),books={"USD":q}),"USD",t)
                value=number(by_time[t])
                if rate and value is not None:
                    out.append(dict(at=stamp(t),value_usd=float(value/100/rate["chf_per_unit"])))
            except (TypeError,ValueError,KeyError,ArithmeticError):continue
    return sorted(out,key=lambda r:r["at"])

def member_projection(community,state):
    from backend.currency_reference import member_core
    try:core=member_core(community.market())
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,ArithmeticError):core={}
    ref=portfolio_reference(state,getattr(community,"native_catalog",None),community.clock(),core=core)
    return projection(state,ref)
