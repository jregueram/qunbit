"""Inventory-scoped exit comparisons. Values are estimated net P&L in USD."""
from collections import deque
from decimal import Decimal as D
from math import sqrt
import json
from statistics import mean


def compare_path(points, basis, sealed_trigger=None):
    """Points carry the full liquidation, first half and remainder at that book."""
    if not points or basis <= 0:
        return {}
    peak = float("-inf")
    history = deque(maxlen=6)
    partial = None
    volatility = None
    last_sample = None
    last_value = None
    for at, full, first, rest in points:
        peak = max(peak, full)
        if partial is None and sealed_trigger is not None and at >= sealed_trigger and first is not None and rest is not None:
            # Never substitute a later quote for a missing trigger book.
            if at == sealed_trigger:
                partial = (at, first)
        if last_sample is not None and at-last_sample > 180:
            history.clear()
            last_sample = None
        if volatility is None and len(history) >= 5 and peak >= .02*basis:
            distance = max(peak/2, 2*sqrt(mean(x*x for x in history))*basis)
            if peak-full >= distance:
                volatility = (at, full)
        if last_sample is None or at-last_sample >= 60:
            if last_sample is not None:
                history.append((full-last_value)/basis)
            last_sample, last_value = at, full
    at, hold, _, rest = points[-1]
    return dict(through=at, hold_usd=hold, partial_at=partial[0] if partial else None,
                partial_usd=(partial[1]+rest if rest is not None and at>partial[0] else None)
                            if partial else (None if sealed_trigger is not None else hold),
                volatility_at=volatility[0] if volatility else None,
                volatility_usd=volatility[1] if volatility else hold)


def confirmed_loss_replay(points, basis):
    """Shadow policy: two consecutive 3% net losses, priced on the next book."""
    previous_loss = None
    signal = None
    for at, full, _, _ in points:
        if signal is not None:
            if 0 < at - signal <= 60:
                return dict(signal_at=signal, priced_at=at, net_usd=full)
            if at <= signal:
                continue
            signal = previous_loss = None
        if basis > 0 and full <= -.03 * basis:
            if previous_loss is not None and 0 < at - previous_loss <= 60:
                signal = at
            previous_loss = at
        else:
            previous_loss = None
    return dict(signal_at=signal, priced_at=None, net_usd=None)


def _reprice_remaining(first, latest, at):
    """Carry the hypothetical first sale to a later *observed* book.

    The original hypothetical reservations were rolled back. Add their volume
    to the later recorded usage only where the level matches. The data contain
    at most the bids swept by both halves, never an inferred deeper level.
    """
    from types import SimpleNamespace
    from paper_trading.native_currency import FeePolicy
    from paper_trading.native_l2_depth88 import Level
    from paper_trading.native_valuation import price_levels
    from paper_trading.native_valuation_study import _usd

    keys = ("market", "venue", "base", "currency", "quantity", "basis_usd")
    if any(first[k] != latest[k] for k in keys):
        return None
    prior_leg = first["legs"][0]
    quantity = D(latest["quantity"])-D(prior_leg["quantity"])
    levels, usage = {}, {}
    for leg in latest["legs"]:
        for part in leg["levels"]:
            p = part["price"]
            if p not in levels:
                levels[p] = Level(D(p),D(part["available"]),part["observed"])
                usage[p] = (D(part["previous_spent"]),part["observed"])
    for part in prior_leg["levels"]:
        p = part["price"]
        if p in levels:
            spent, t = usage[p]
            if part["observed"] > t:
                return None
            usage[p] = (spent+D(part["quantity"]), t)
    q = SimpleNamespace(**{k:latest[k] for k in ("venue","market","base","currency")})
    policy = FeePolicy(**{k:D(v) for k,v in latest["policy"].items()})
    sale, _ = price_levels(q,"sell",quantity,levels.values(),at,policy,previous=usage,**latest["rules"])
    net = sale.cash_delta
    if q.currency != "USD":
        origin = prior_leg["conversion"]
        leg = latest["legs"][0]
        r = leg["conversion"]
        if r["market"] != origin["market"] or r["stamp"] < origin["stamp"]:
            return None
        spent, stamp = leg["fx_prior"] or (0,0)
        spent = D(spent)
        if origin["level"] == r["level"]:
            spent += D(origin["quantity"])
        prior = {r["level"]:(spent,stamp)}
        ctx = SimpleNamespace(at=at, fx=dict(venue="kraken", market=r["market"], base=q.currency,
                             currency="USD", book=r["book"], on_demand=True, sell=dict(prior=prior)))
        net = _usd(ctx,sale)[0]
    return net-(D(latest["basis_usd"])-D(prior_leg["basis_usd"]))


def variants(db, market):
    from paper_trading.native_exit_study import SPLIT_VERSION
    reports=[]
    tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for rid,basis,trigger,trigger_profit,intent,opening in db.execute("""
        SELECT s.receipt,s.basis_usd,s.triggered,s.trigger_profit_usd,t.payload,f.receipt
        FROM native_exit_study s JOIN native_order_fills f ON f.request_id=s.receipt
        JOIN native_order_tickets t ON t.id=f.ticket_id WHERE s.market=? ORDER BY s.checked""",(market,)):
        rows=db.execute("""SELECT checked,units,profit_usd FROM native_exit_marks
                           WHERE receipt=? ORDER BY checked""",(rid,)).fetchall()
        if not rows:
            continue
        versioned={}
        if "native_exit_split_evidence" in tables:
            versioned = {t:(status,payload) for t,status,payload in db.execute("""
                SELECT checked,status,payload FROM native_exit_split_evidence
                WHERE receipt=? AND version=?""",(rid,SPLIT_VERSION))}
        measured={}
        historical=0
        if "native_exit_split_marks" in tables:
            for t,a,b in db.execute("""SELECT checked,first_usd,rest_usd
                        FROM native_exit_split_marks WHERE receipt=?""",(rid,)):
                if t not in versioned:
                    historical+=1
                elif versioned[t][0]=="measured" and a is not None and b is not None:
                    measured[t]=(float(a),float(b))
        points=[(t,float(profit),*measured.get(t,(None,None))) for t,_,profit in rows]
        partial=compare_path(points,float(basis),trigger)
        last=points[-1][0]
        pricing="no_trigger" if trigger is None else "split_unavailable"
        if trigger is not None:
            partial["partial_usd"]=None
            if trigger in measured and last in measured and last>trigger:
                try:
                    first=json.loads(versioned[trigger][1])
                    rest=_reprice_remaining(first,json.loads(versioned[last][1]),last)
                    if rest is not None:
                        partial["partial_usd"]=float(D(str(measured[trigger][0]))+rest)
                        pricing=SPLIT_VERSION
                except (KeyError, ValueError, TypeError, IndexError, ArithmeticError):
                    pricing="split_unverifiable"
            elif trigger not in versioned:
                pricing="historical_unverified"
        partial.update(continuous_from=points[0][0], entry_at=json.loads(opening)["at"], marks=len(rows),
                       split_books=len(measured), historical_split_books=historical,
                       incomplete_splits=sum(s!="measured" for s,_ in versioned.values()),
                       partial_pricing=pricing, receipt=rid)
        partial["confirmed_loss_shadow_v1"]=confirmed_loss_replay(points,float(basis))
        reports.append(partial)
    return reports
