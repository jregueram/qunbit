"""Read-only campaign metrics. No quote requests, reservations or routing decisions."""
from decimal import Decimal as D

from paper_trading.v2_market import stamp


def conversion_cost(side, raw, gross, fee):
    """Observed USD bid/ask legs. Includes adverse execution rounding and explicit fee once."""
    difference = D(gross)-raw if side=="buy" else raw-D(gross)
    return difference+D(fee)


def member_conversion(trades):
    fees=cost=D(0)
    for t in trades:
        if t["asset"] in ("USDT","EUR"):
            fees+=D(t["fee"])
            raw=sum((D(part["price"])*D(part["quantity"]) for part in t["levels"]),D(0))
            cost+=conversion_cost(t["side"],raw,t["gross"],t["fee"])
    return fees,cost


def summary(scope, opened, opening, equity, exposure, all_usd_cash, fx_fees, estimate=None):
    """Cash PnL requires a fully closed USD book. Never impute an unavailable exit."""
    change = equity - opening if opening is not None and equity is not None else None
    net = change if all_usd_cash else None
    projected = D(estimate) - opening if estimate is not None and opening is not None else None
    pct = 100 * exposure / equity if equity and equity > 0 and exposure is not None else None
    return dict(scope=scope, opened_at=stamp(opened), reference="USD",
                exposure_pct=str(pct) if pct is not None else None,
                conversion_fees_usd=str(fx_fees),
                settled_pnl_usd=str(net) if net is not None else None,
                liquidation_pnl_estimate_usd=str(projected) if projected is not None else None)


def owner_history(db, epoch, now):
    """Peak and bid are the existing risk observations rounded to cents."""
    observations, worst = db.execute("""
        SELECT count(*), max(100.0 * (peak_minor-equity_minor) / peak_minor)
        FROM native_risk_observations WHERE epoch_sha=? AND at<=? AND peak_minor>0
        """, (epoch, now)).fetchone()
    completed, valued = db.execute("""
        SELECT count(*), count(equity_usd) FROM native_runtime_cycles
        WHERE epoch_sha=? AND started<=finished AND finished<=?""", (epoch, now)).fetchone()
    return dict(max_bid_drawdown_pct=worst, observations=observations,
                completed_cycles=completed, valued_cycles=valued, asof=stamp(now))


def member_history(points, opening, now):
    peak, worst = opening, D(0)
    for row in points:
        value = D(row["value_usd"])
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, 100 * (peak - value) / peak)
    return dict(max_bid_drawdown_pct=float(worst) if points else None,
                observations=len(points), asof=stamp(now))


def member_realized(plan, trades):
    """Manual paper account. A legacy holding has no known USD cost basis."""
    if plan["opening"]["units"]:
        return None
    units = basis = realized = D(0)
    for fill in trades:
        quantity, gross, fee = (D(fill[k]) for k in ("quantity", "gross", "fee"))
        if fill["side"] == "buy":
            units += quantity
            basis += gross + fee
        else:
            if not 0 < quantity <= units:
                return None
            used = basis if quantity == units else basis * quantity / units
            realized += gross - fee - used
            units -= quantity
            basis -= used
    return {"USD": str(realized)}
