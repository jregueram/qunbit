"""Independent, deterministic long-only veto. All monetary parameters are CHF cents."""


def loss_limit(equity, peak, day_open):
    if equity * 100 <= peak * 90:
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
        # Autonomous sizing may use more cash, but it never bypasses hard loss stops.
        return loss_limit(projected, peak, day_open)
    if gross + fee > equity * 15 // 100:
        return "order_size_limit"
    if exposure > projected * 25 // 100:
        return "asset_limit"
    return loss_limit(projected, peak, day_open)
