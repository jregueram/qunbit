"""CHF cash reserve and cash-flow-neutral, persistent UTC session risk for one account."""

from dataclasses import dataclass, replace
from paper_trading.v2_sizing import value
from paper_trading.v2_market import stamp

MAX_EXPOSURE_PERCENT = 40
SESSION_DRAWDOWN_PERCENT = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_sessions(
    day TEXT PRIMARY KEY, opening_equity INTEGER NOT NULL, opening_capital INTEGER NOT NULL,
    high INTEGER NOT NULL, stopped_at REAL
) WITHOUT ROWID;
"""


def spendable_cash(equity, cash, *, autonomous=False):
    """Cash available for voluntary new exposure after reserving CHF, in cents."""
    if autonomous:
        return max(0, cash)
    reserve = (equity * (100 - MAX_EXPOSURE_PERCENT) + 99) // 100
    return max(0, cash - reserve)


def directional_crypto(db, holdings, marks, *, candidate=None):
    """Marked CHF cents of BTC, ETH and the spot crypto/meme holdings across venues."""
    assets = {"BTC", "ETH"}
    assets.update(key for (key,) in db.execute(
        "SELECT wallet_asset FROM market_instruments WHERE kind IN ('crypto','meme') "
        "AND label NOT IN ('PAXG','XAUT')"
    ))
    if candidate is not None:
        assets.add(candidate)
    return sum(value(holdings[key], marks[key]) for key in assets if holdings.get(key, 0))


@dataclass(frozen=True)
class Session:
    day: str
    opening_equity: int
    opening_capital: int
    high: int
    stopped_at: float | None
    capital: int

    def adjusted(self, equity):
        return equity - (self.capital - self.opening_capital)

    def observe(self, equity, at):
        adjusted = self.adjusted(equity)
        high = max(self.high, adjusted)
        stopped = self.stopped_at
        if stopped is None and adjusted * 100 <= high * (100 - SESSION_DRAWDOWN_PERCENT):
            stopped = at
        return replace(self, high=high, stopped_at=stopped)

    def save(self, db):
        db.execute("""INSERT INTO risk_sessions VALUES(?,?,?,?,?)
            ON CONFLICT(day) DO UPDATE SET high=max(high,excluded.high),
            stopped_at=coalesce(stopped_at,excluded.stopped_at)
            WHERE high<excluded.high OR (stopped_at IS NULL AND excluded.stopped_at IS NOT NULL)""",
            (self.day, self.opening_equity, self.opening_capital, self.high, self.stopped_at))

    def gate(self, side, projected, cash_after, *, autonomous=False):
        if side != "buy":
            return None  # Reductions remain possible even after a stop.
        if self.stopped_at is not None:
            return "session_loss_stop"
        if self.adjusted(projected) * 100 <= self.high * (100 - SESSION_DRAWDOWN_PERCENT):
            return "session_loss_projected"
        if autonomous:
            return None  # Retain autonomous sizing, not a bypass of loss stops.
        if (projected - cash_after) * 100 > projected * MAX_EXPOSURE_PERCENT:
            return "portfolio_exposure_limit"
        return None


def current(db, at, equity, account):
    day = stamp(at)[:10]
    saved = db.execute("SELECT * FROM risk_sessions WHERE day=?", (day,)).fetchone()
    capital = db.execute("SELECT coalesce(sum(value_cents),0) FROM funding").fetchone()[0]
    if saved:
        return Session(*saved, capital)
    opening = account["day_open"] if account["day"] == day else equity
    return Session(day, opening, capital, opening, None, capital)
