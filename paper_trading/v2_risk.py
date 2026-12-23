"""Independent long-only veto; amounts are minor units of a single valuation currency."""
import json
from pathlib import Path

DEFAULT_DRAWDOWN=10
RECOVERY_POLICY={"mode":"paper","max_drawdown_pct":15,"recovery_order_pct":8}

def recovery_policy(directory):
    try:
        p=json.loads((Path(directory)/"paper-recovery-policy.json").read_bytes())
        return RECOVERY_POLICY.copy() if p==RECOVERY_POLICY else None
    except (OSError,ValueError,TypeError):
        return None

def drawdown_percent(policy):
    return 15 if policy==RECOVERY_POLICY else DEFAULT_DRAWDOWN

def recovery_cash_cap(equity,peak,policy):
    if policy==RECOVERY_POLICY and equity*100<=peak*90:
        return max(0,equity*policy["recovery_order_pct"]//100)
    return None

def recovery_order_veto(equity,peak,spend,policy):
    cap=recovery_cash_cap(equity,peak,policy)
    return "recovery_order_size_limit" if cap is not None and spend>cap else None


def loss_limit(equity, peak, day_open, *, policy=None):
    if equity * 100 <= peak * (100-drawdown_percent(policy)):
        return "drawdown_limit"
    if equity * 100 <= day_open * 95:
        return "daily_loss_limit"
    return None


def veto(
    *,
    book,
    now,
    side,
    quantity,
    held,
    gross,
    fee,
    cash,
    equity,
    projected,
    peak,
    day_open,
    exposure,
    halted,
    autonomous=False,
    policy=None,
):
    if halted:
        return "emergency_stop"
    if not book.current(now):
        return "stale_or_future_book"
    if not autonomous and (book.ask - book.bid) / book.mid > 0.015:
        return "wide_spread"
    if quantity <= 0 or gross <= 0 or (not autonomous and gross < 100):
        return "below_lot"
    if projected <= 0:
        return "insolvent"
    if side == "sell":
        return "short_disabled" if quantity > held else None
    if side != "buy":
        return "invalid_side"
    if gross + fee > cash:
        return "insufficient_cash"
    if autonomous:
        return recovery_order_veto(equity,peak,gross+fee,policy) or loss_limit(projected,peak,day_open,policy=policy)
    if gross + fee > equity * 15 // 100:
        return "order_size_limit"
    if exposure > projected * 25 // 100:
        return "asset_limit"
    return loss_limit(projected, peak, day_open)
