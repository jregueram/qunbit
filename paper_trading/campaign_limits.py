"""CHF paper campaign concentration, including capital and entry fees still at risk."""
from collections import defaultdict
from decimal import Decimal as D, ROUND_CEILING
from paper_trading.v2_market import SCALE


def snapshot(db, positions, marks, equity):
    genesis=db.execute("SELECT value_cents FROM funding WHERE id='genesis' AND asset='CHF'").fetchone()
    if not genesis or genesis[0]!=10000:
        return None
    instruments={key:(label.upper(),market.partition(":")[0]) for key,label,market in
                 db.execute("SELECT wallet_asset,label,market_key FROM market_instruments")}
    held={k for k,n in positions.items() if k!="CHF" and n}
    bases,venues=defaultdict(int),defaultdict(int)
    valid=True
    for key in held:
        units=0
        cost=D(0)
        history=db.execute("""SELECT side,units,gross,fee FROM (
            SELECT 'buy' AS side,units,value_cents AS gross,0 AS fee,
                   (julianday(at)-2440587.5)*86400 AS at,-1 AS route,rowid AS seq FROM funding WHERE asset=?
            UNION ALL SELECT side,units,gross,fee,at,0,id FROM fills WHERE asset=?
            UNION ALL SELECT side,units,gross,fee,at,1,rowid FROM market_fills WHERE wallet_asset=?
            ) ORDER BY at,route,seq""",(key,key,key))
        for side,n,gross,fee in history:
            if side=="buy":
                cost+=gross+fee
                units+=n
            elif 0<n<=units:
                cost*=D(units-n)/units
                units-=n
            else:
                valid=False
        if key not in marks or units!=positions[key]:
            valid=False
            continue
        base,venue=instruments.get(key,(key.upper(),"kraken"))
        exposure=int(max(cost,D(units)*marks[key]*100/SCALE).to_integral_value(rounding=ROUND_CEILING))
        bases[base]+=exposure
        venues[venue]+=exposure
    return dict(valid=valid,equity_cents=equity,cash_cents=positions["CHF"],bases=dict(bases),venues=dict(venues))


def allowance(state,asset,venue,order_cost=0):
    if state is None:
        return None
    asset=asset.upper()
    asset_room=max(0,state["equity_cents"]*15//100-state["bases"].get(asset,0))
    venue_room=max(0,state["equity_cents"]*35//100-state["venues"].get(venue,0))
    permitted=min(asset_room,venue_room,state["cash_cents"]) if state["valid"] else 0
    return dict(asset=asset,venue=venue,asset_pct=15,venue_pct=35,asset_room_cents=asset_room,
                venue_room_cents=venue_room,permitted_cents=permitted,order_cost_cents=order_cost)
