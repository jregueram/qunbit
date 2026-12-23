"""Separate the slow allocation from the intraday strategy's paper buying budget."""

from math import sqrt
from statistics import fmean, stdev

from backend.identity import Denied
from paper_trading.entry_fees import AS_OF, entry_reserve
from paper_trading.v2_market import SCALE
from paper_trading.v2_opportunities import SIZES
from paper_trading.v2_sizing import FEE, MIN_FEE_CENTS, SLIPPAGE, amount, reserved_fee_cents

DAY = 86400
REVIEW_DAYS = 60
MIN_DAYS = 20
VERSION = "weekly-tactical-v1"
EVIDENCE_VERSION = f"{VERSION}/{AS_OF}/{FEE}/{MIN_FEE_CENTS}/{SLIPPAGE}"
SCHEMA = """
CREATE TABLE IF NOT EXISTS budget_inventory(
 asset TEXT PRIMARY KEY, version TEXT NOT NULL, route TEXT, units INTEGER NOT NULL,
 paid INTEGER NOT NULL, received INTEGER NOT NULL, opened REAL NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS budget_episodes(
 id INTEGER PRIMARY KEY, version TEXT NOT NULL, route TEXT NOT NULL,
 opened REAL NOT NULL, closed REAL NOT NULL, paid INTEGER NOT NULL, net INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS budget_episodes_by_route ON budget_episodes(version,route,closed);
"""


class PolicyChanged(Denied):
    """A refused stale approval may only be retried after full weekly reselection."""


def record_fill(db, *, asset, route, side, prior_units, units, gross, fee, market, now):
    """Keep complete flat-to-flat cycles. Mixed/manual/inherited inventory cannot graduate a route."""
    prior = db.execute("SELECT version,route,units,paid,received,opened FROM budget_inventory WHERE asset=?",
                       (asset,)).fetchone()
    paid = received = 0
    opened = now
    attributable = route if prior_units == 0 else None
    if prior and prior[0] == EVIDENCE_VERSION and prior[2] == prior_units:
        _, old_route, _, paid, received, opened = prior
        attributable = old_route if old_route == route else None
    rates = [bps for bps, _ in entry_reserve(market)]
    friction = max(fee, reserved_fee_cents(gross, rates))
    if side == "buy":
        paid += gross + friction
        inventory = prior_units + units
    else:
        received += gross - friction
        inventory = prior_units - units
    if inventory:
        db.execute("INSERT OR REPLACE INTO budget_inventory VALUES(?,?,?,?,?,?,?)",
                   (asset, EVIDENCE_VERSION, attributable, inventory, paid, received, opened))
        return
    db.execute("DELETE FROM budget_inventory WHERE asset=?", (asset,))
    if attributable and paid and now >= opened:
        db.execute("INSERT INTO budget_episodes(version,route,opened,closed,paid,net) VALUES(?,?,?,?,?,?)",
                   (EVIDENCE_VERSION, attributable, opened, now, paid, received - paid))


def evidence(db, route, now, market=None, book=None):
    cutoff = int(now // DAY) * DAY
    rows = db.execute("""
        SELECT CAST(closed/? AS INTEGER),sum(net)*1.0/sum(paid),sum(net) FROM budget_episodes
         WHERE version=? AND route=? AND opened>=? AND closed<?
         GROUP BY 1 ORDER BY 1""", (DAY, EVIDENCE_VERSION, route, cutoff - REVIEW_DAYS * DAY, cutoff)).fetchall()
    returns = [row[1] for row in rows]
    n = len(returns)
    positive = sum(r > 0 for r in returns)
    negative = sum(r < 0 for r in returns)
    recent = bool(rows and cutoff // DAY - rows[-1][0] <= 7)
    mean = fmean(returns) if n else 0
    absolute = fmean(map(abs, returns)) if n else 0
    lower = mean - 2 * stdev(returns) / sqrt(n) if n >= 2 else None
    validated = bool(n >= MIN_DAYS and recent and lower > 0 and
                     min(fmean(returns[:n//2]), fmean(returns[n//2:])) > 0 and
                     min(sum(r[2] for r in rows[:n//2]), sum(r[2] for r in rows[n//2:])) > 0)
    if validated:
        # A long-lived losing position must not disappear from the graduation decision
        # just because the strategy has not closed it. Give no credit for open gains.
        open_rows = db.execute("SELECT units,paid,received FROM budget_inventory WHERE version=? AND route=?",
                               (EVIDENCE_VERSION, route))
        accumulated = sum(r[2] for r in rows)
        for units, paid, received in open_rows:
            proceeds = 0
            if market and book and book.current(now) and units <= book.bid_size * SCALE:
                reserve = [bps for bps, _ in entry_reserve(market)]
                _, gross, fee = amount(book, "sell", units, legs=len(reserve))
                proceeds = max(0, gross - max(fee, reserved_fee_cents(gross, reserve)))
            loss = min(0, received + proceeds - paid)
            accumulated += loss
            if accumulated <= 0 or (paid and loss / paid <= -lower * n):
                validated = False
                break
    balance = mean / absolute if absolute and recent else 0
    return positive, negative, n, balance * min(n / MIN_DAYS, 1), validated


def effective(db, slow, base, kind, now, verdict, route, *, market=None, book=None):
    prior = slow.buy_policy(base, kind, now)
    if (prior.get("source") == "unrelated_asset" or not verdict or verdict.get("veto") is not False
            or verdict.get("side") != "buy" or verdict.get("asset") != route.removeprefix("core/")
            or not verdict.get("applied", 0) or not 0 < verdict.get("factor", 0) <= 1):
        return prior
    positive, negative, count, confidence, validated = evidence(db, route, now, market, book)
    if prior.get("source") == "weekly_inputs_pending" and not validated:
        return prior
    factor = verdict["factor"]
    pilot = 100 * min(SIZES)
    # A small tactical allocation can coexist with a defensive weekly portfolio.
    # Only independently observed performance increases the exploratory allocation.
    extra = factor * (pilot + (100 * max(SIZES) - pilot) * max(0, confidence)
                      + pilot * 0.5 * min(0, confidence))
    weekly_asset = prior.get("cap_pct")
    weekly_basket = prior.get("crypto_cap_pct")
    asset_cap = round((weekly_asset or 0) + extra, 8)
    basket_cap = round((weekly_basket or 0) + extra, 8) if kind in {"crypto", "meme"} else None
    return {**prior, "allow": True, "cap_pct": None if validated else asset_cap,
            "crypto_cap_pct": None if validated else basket_cap,
            "weekly_asset_pct": weekly_asset, "weekly_basket_pct": weekly_basket,
            "committee_factor": factor, "positive_blocks": positive, "negative_blocks": negative,
            "evidence_days": count, "review_days": REVIEW_DAYS, "policy_version": VERSION,
            "budget_mode": "validated" if validated else "adaptive" if count else "pilot"}
