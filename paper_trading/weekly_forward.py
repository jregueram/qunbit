"""Prospective weekly paper experiment. Its journal is independent of the owner wallet."""

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP
from decimal import Decimal as D

from paper_trading.market_orders import converted, market_book, request_json
from paper_trading.v2_market import stamp
from strategies.weekly_trend import rebalance, target

PAIRS = {
    "BTC": "XXBTZUSD",
    "ETH": "XETHZUSD",
    "SOL": "SOLUSD",
    "XRP": "XXRPZUSD",
    "DOGE": "XDGUSD",
    "ADA": "ADAUSD",
}
DAY = 86400
UNIT = D(".00000001")
CENT = D(".01")
# Per leg: 10 bp fee and 5 bp slippage. Both observed spreads are in the book.
FRICTION = D(".0015")
INITIAL = D(10000)
WINDOW = 15 * 60


class DailyPrices(dict):
    """CHF closes with the native observations needed to reproduce the signal."""

    def __init__(self, native, times):
        self.evidence = {
            "pairs": {**PAIRS, "FX": "USDCHF"},
            "interval_seconds": DAY,
            "first_end": times[0],
            "last_end": times[-1],
            "closes": {s: [str(raw[t]) for t in times] for s, raw in native.items()},
        }
        super().__init__(
            {s: [native[s][t] * native["FX"][t] for t in times] for s in PAIRS}
        )


def daily_closes(end):
    if end % DAY:
        raise ValueError("El cierre debe coincidir con medianoche UTC")

    def fetch(pair):
        data = request_json(
            "https://api.kraken.com/0/public/OHLC", {"pair": pair, "interval": 1440}
        )
        if data.get("error"):
            raise ValueError(f"OHLC diario no disponible para {pair}")
        result = {}
        for r in data["result"][pair][:-1]:
            t = int(r[0]) + DAY
            if not end - 180 * DAY <= t <= end:
                continue
            p = D(r[4])
            if t % DAY or not p.is_finite() or p <= 0 or t in result:
                raise ValueError("Vela diaria no válida")
            result[t] = p
        if len(result) != 181:
            raise ValueError("Faltan cierres diarios consecutivos")
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        raw = dict(
            zip(
                [*PAIRS, "FX"],
                pool.map(fetch, [*PAIRS.values(), "USDCHF"]),
                strict=True,
            )
        )
    times = range(end - 180 * DAY, end + 1, DAY)
    prices = DailyPrices(raw, times)
    if any(not p.is_finite() or p <= 0 for series in prices.values() for p in series):
        raise ValueError("Cierre diario inválido")
    return prices


def current_books():
    fx = market_book("kraken", "USDCHF")
    with ThreadPoolExecutor(max_workers=3) as pool:
        native = dict(
            zip(
                PAIRS,
                pool.map(lambda p: market_book("kraken", p), PAIRS.values()),
                strict=True,
            )
        )
    return fx, native


class WeeklyForward:
    def __init__(
        self, directory, *, closes=daily_closes, books=current_books, clock=time.time
    ):
        self.path = directory / "weekly-forward.sqlite3"
        self.closes, self.books, self.clock = closes, books, clock
        self.stop = threading.Event()
        self.thread = None
        self.status = {"status": "iniciando", "mode": "paper_shadow"}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS observations(
                    end INTEGER PRIMARY KEY,known REAL NOT NULL,targets TEXT NOT NULL,markets TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS accounts(name TEXT PRIMARY KEY,cash TEXT NOT NULL,positions TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS weekly_results(
                    end INTEGER PRIMARY KEY,at REAL NOT NULL,fills TEXT NOT NULL,books TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS daily_inputs(end INTEGER PRIMARY KEY,evidence TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS daily_equity(
                    end INTEGER PRIMARY KEY,balances TEXT NOT NULL,observed_pnl TEXT NOT NULL);
                """)
            for name in ("trend", "passive"):
                db.execute(
                    "INSERT OR IGNORE INTO accounts VALUES(?,?,?)",
                    (name, str(INITIAL), "{}"),
                )

    def step(self):
        now = self.clock()
        day = int(now // DAY) * DAY
        weekday = datetime.fromtimestamp(day, UTC).weekday()
        with closing(sqlite3.connect(self.path)) as db:
            if weekday == 1 and now < day + WINDOW:
                decision = db.execute(
                    "SELECT known,targets,markets FROM observations WHERE end=? AND known>=? AND known<=?",
                    (day - DAY, day - DAY, now - DAY),
                ).fetchone()
                if (
                    decision
                    and not db.execute(
                        "SELECT 1 FROM weekly_results WHERE end=?", (day,)
                    ).fetchone()
                ):
                    self.execute(db, day, decision[0], *map(json.loads, decision[1:]))
            today = db.execute(
                "SELECT known,targets,markets FROM observations WHERE end=?", (day,)
            ).fetchone()
            if today is None:
                prices = self.closes(day)
                targets = {
                    s: target(list(map(float, seq))) for s, seq in prices.items()
                }
                if set(targets) != set(PAIRS) or None in targets.values():
                    raise ValueError("Historial diario insuficiente")
                marks = {s: str(seq[-1]) for s, seq in prices.items()}
                with db:
                    known = self.clock()
                    if not day <= known < day + DAY:
                        return
                    saved = db.execute(
                        "INSERT OR IGNORE INTO observations VALUES(?,?,?,?)",
                        (day, known, json.dumps(targets), json.dumps(marks)),
                    )
                    if saved.rowcount and hasattr(prices, "evidence"):
                        db.execute(
                            "INSERT INTO daily_inputs VALUES(?,?)",
                            (day, json.dumps(prices.evidence, separators=(",", ":"))),
                        )
                today = db.execute(
                    "SELECT known,targets,markets FROM observations WHERE end=?", (day,)
                ).fetchone()
            targets, marks = map(json.loads, today[1:])
            balance, pnl = self.close_equity(db, day, marks)
            self.status = {
                "status": "observando",
                "mode": "paper_shadow",
                "close_at": stamp(day),
                "known_at": stamp(today[0]),
                "targets": targets,
                "equity_at_daily_close_chf": balance,
                "observed_pnl_at_close_chf": pnl,
                "weeks_executed": db.execute(
                    "SELECT count(*) FROM weekly_results"
                ).fetchone()[0],
            }

    @staticmethod
    def close_equity(db, day, marks):
        saved = db.execute(
            "SELECT balances,observed_pnl FROM daily_equity WHERE end=?", (day,)
        ).fetchone()
        if saved:
            return tuple(map(json.loads, saved))
        cash = dict.fromkeys(("trend", "passive"), INITIAL)
        holdings = {k: {} for k in cash}
        # A close at midnight precedes every fill in that UTC day, including
        # the rebalance made a few seconds later against freshly observed books.
        for (raw,) in db.execute(
            "SELECT fills FROM weekly_results WHERE at<? ORDER BY at", (day,)
        ):
            for name, fills in json.loads(raw).items():
                for fill in fills:
                    sign = 1 if fill["side"] == "buy" else -1
                    k = fill["asset"]
                    holdings[name][k] = holdings[name].get(k, D(0)) + sign * D(
                        fill["units"]
                    )
                    cash[name] -= sign * D(fill["chf"])
        balances, pnl = {}, {}
        for name, account in holdings.items():
            net = cash[name] + sum(q * D(marks[s]) for s, q in account.items())
            balances[name] = float(net.quantize(CENT))
            pnl[name] = float((net - INITIAL).quantize(CENT)) if account else None
        with db:
            db.execute(
                "INSERT OR IGNORE INTO daily_equity VALUES(?,?,?)",
                (day, json.dumps(balances), json.dumps(pnl)),
            )
        return balances, pnl

    def execute(self, db, day, known, targets, monday_marks):
        fx, native = self.books()
        with db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            if not day - DAY <= known <= now - DAY or not day <= now < day + WINDOW:
                return
            if not all(
                b.current(now) and b.received_at is not None and b.received_at >= day
                for b in (fx, *(native[s] for s in PAIRS))
            ):
                return
            books = {s: converted(native[s], fx) for s in PAIRS}
            if db.execute(
                "SELECT 1 FROM weekly_results WHERE end=?", (day,)
            ).fetchone():
                return
            first = not db.execute("SELECT 1 FROM weekly_results LIMIT 1").fetchone()
            executions = {}
            for name, cash, positions in db.execute(
                "SELECT * FROM accounts"
            ).fetchall():
                if name == "passive" and not first:
                    continue
                wallet = {s: D(q) for s, q in json.loads(positions).items()}
                cash = D(cash)
                marks = {s: D(p) for s, p in monday_marks.items()}
                capital = cash + sum(q * marks[s] for s, q in wallet.items())
                requests = {}
                for s in PAIRS:
                    weight = D(".1") if name == "passive" else D(str(targets[s]))
                    held = wallet.get(s, D(0))
                    if rebalance(float(held * marks[s] / capital), float(weight)):
                        requests[s] = (weight * capital / marks[s] - held).quantize(
                            UNIT, rounding=ROUND_DOWN
                        )
                fills = []
                fx_left = {"buy": fx.ask_size, "sell": fx.bid_size}
                for s, delta in sorted(requests.items(), key=lambda row: row[1] > 0):
                    if not delta:
                        continue
                    side = "buy" if delta > 0 else "sell"
                    price = books[s].ask if delta > 0 else books[s].bid
                    usd = native[s].ask if delta > 0 else native[s].bid
                    price *= (1 + FRICTION) ** 2 if delta > 0 else (1 - FRICTION) ** 2
                    depth = native[s].ask_size if delta > 0 else native[s].bid_size
                    usd_settlement = usd * (1 + FRICTION if delta > 0 else 1 - FRICTION)
                    qty = min(abs(delta), depth, fx_left[side] / usd_settlement)
                    if delta > 0:
                        qty = min(qty, cash / price)
                    qty = qty.quantize(UNIT, rounding=ROUND_DOWN)
                    gross = (qty * price).quantize(
                        CENT, rounding=ROUND_UP if delta > 0 else ROUND_DOWN
                    )
                    if gross < 1:
                        continue
                    fx_left[side] -= qty * usd_settlement
                    wallet[s] = wallet.get(s, D(0)) + (qty if delta > 0 else -qty)
                    cash += -gross if delta > 0 else gross
                    fills.append(
                        {
                            "asset": s,
                            "side": side,
                            "units": str(qty),
                            "chf": str(gross),
                            "usd_settlement": str(qty * usd_settlement),
                            "price_chf": str(price),
                        }
                    )
                executions[name] = fills
                db.execute(
                    "UPDATE accounts SET cash=?,positions=? WHERE name=?",
                    (
                        str(cash),
                        json.dumps({s: str(q) for s, q in wallet.items()}),
                        name,
                    ),
                )
            evidence = {k: b.record() for k, b in {**native, "USDCHF": fx}.items()}
            db.execute(
                "INSERT INTO weekly_results VALUES(?,?,?,?)",
                (day, now, json.dumps(executions), json.dumps(evidence)),
            )

    def start(self):
        def run():
            while not self.stop.is_set():
                try:
                    self.step()
                except (
                    OSError,
                    sqlite3.Error,
                    ValueError,
                    KeyError,
                    TypeError,
                    ArithmeticError,
                    IndexError,
                ) as exc:
                    self.status = {
                        **self.status,
                        "status": "esperando_datos",
                        "cause": type(exc).__name__,
                    }
                self.stop.wait(60)

        self.thread = threading.Thread(
            target=run, daemon=True, name="qunbit-semanal-prospectivo"
        )
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
