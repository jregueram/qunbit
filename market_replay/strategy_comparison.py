"""Reproduce the CHF strategy comparison offline. Run as python -m market_replay.strategy_comparison."""

import argparse
import gzip
import hashlib
import itertools
import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from statistics import fmean, median

from agents.analysts import technical
from agents.quantum_allocation import allocation, buy_cap
from paper_trading import v2_bars
from paper_trading.v2_engine import MAX_SIGNAL_AGE, canon
from paper_trading.v2_market import (
    BAR_SECONDS,
    OHLC_SOURCE,
    PAIRS,
    SCALE,
    Book,
    D,
    PublicBooks,
    stamp,
)
from paper_trading.v2_opportunities import SIZES, WINDOWS, scan
from paper_trading.v2_risk import veto
from paper_trading.v2_sizing import (
    FEE,
    MIN_FEE_CENTS,
    SLIPPAGE,
    amount,
    size_order,
    value,
)

INPUT = Path("docs/STRATEGY_COMPARISON_INPUT.json.gz")
REPORT = Path("docs/STRATEGY_COMPARISON.json")
NAMES = ("qunbit_screen_qaoa", "qunbit_screen", "momentum_5", "sma_5_20", "cash")
INITIAL = 1_000_000  # CHF cents
LAG = 15


def digest(obj):
    return hashlib.sha256(canon(obj).encode()).hexdigest()


def freeze(capture, target):
    raw = capture.read_bytes()
    frames = json.loads(gzip.decompress(raw))
    start, end = frames[0]["t"], frames[-1]["t"]
    since = int(start // BAR_SECONDS - max(WINDOWS) - 3) * BAR_SECONDS
    ohlc, urls = {}, {}
    for asset, pair in PAIRS.items():
        query = f"interval=5&since={since}"
        urls[asset] = f"https://api.kraken.com/0/public/OHLC?pair={pair}&{query}"
        rows = PublicBooks()._read("OHLC", pair, query)
        ohlc[asset] = [
            r for r in rows[:-1] if since <= r[0] and r[0] + BAR_SECONDS <= end
        ]
        if not ohlc[asset] or ohlc[asset][0][0] > start - max(WINDOWS) * BAR_SECONDS:
            raise ValueError(
                f"El REST ya no cubre el calentamiento solicitado para {pair}"
            )
    frozen = {
        "frames": frames,
        "ohlc": ohlc,
        "urls": urls,
        "ohlc_retrieved_at": stamp(time.time()),
        "bbo_gzip_sha256": hashlib.sha256(raw).hexdigest(),
    }
    target.write_bytes(gzip.compress(canon(frozen).encode(), mtime=0))


def frame_books(frame):
    result = {}
    for asset in PAIRS:
        rec = frame["books"][asset]
        # Where receipt was absent, the snapshot proves it was available by t.
        result[asset] = Book(
            *[D(rec[k]) for k in ("bid", "ask", "bid_size", "ask_size")],
            rec["bid_at"],
            rec["ask_at"],
            rec.get("received_at", frame["t"]),
        )
    return result


def signal_table(series, books, now):
    observed = {
        a: closes + ([float(books[a].mid)] if books[a].current(now) else [])
        for a, closes in series.items()
    }
    qunbit = (
        technical({"history": observed})[1]["signals"] if any(observed.values()) else {}
    )
    momentum, ma = {}, {}
    for asset, prices in observed.items():
        # All three rules receive identical as-of prices. Require a full benchmark window.
        if len(prices) >= 6:
            momentum[asset] = direction(prices[-1] - prices[-6])
        if len(prices) >= 20:
            ma[asset] = direction(fmean(prices[-5:]) - fmean(prices[-20:]))
    return {
        "qunbit_screen_qaoa": qunbit,
        "qunbit_screen": qunbit,
        "momentum_5": momentum,
        "sma_5_20": ma,
        "cash": {},
    }


def direction(diff):
    return "buy" if diff > 0 else "sell" if diff < 0 else "hold"


@dataclass(frozen=True)
class Intent:
    asset: str
    side: str
    at: float
    qty: int
    target: float
    quantum_at_decision: dict | None = None


@dataclass
class Portfolio:
    cash: int = INITIAL
    held: dict = field(default_factory=lambda: dict.fromkeys(PAIRS, 0))
    peak: int = INITIAL
    worst_drawdown: float = 0
    fees: int = 0
    spread: D = field(default_factory=D)
    slip: D = field(default_factory=D)
    fills: list = field(default_factory=list)
    used: set = field(default_factory=set)
    last_fill: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    rejected: Counter = field(default_factory=Counter)
    scored: int = 0
    eligible: int = 0
    quantum_rejections: int = 0

    def equity(self, marks):
        return self.cash + sum(
            value(q, marks[a].mid) for a, q in self.held.items() if q
        )

    def drawdown(self, marks):
        equity = self.equity(marks)
        self.peak = max(equity, self.peak)
        self.worst_drawdown = max(self.worst_drawdown, 100 * (1 - equity / self.peak))

    def choose(self, name, now, series, books, marks, signals, news_open, quantum):
        proposals = []
        valuation_ok = all(not q or books[a].current(now) for a, q in self.held.items())
        for a, book in books.items():
            side = signals.get(a, "hold")
            equity = self.equity(marks)
            target = max(SIZES)
            filtered = name == "qunbit_screen_qaoa"
            if filtered or name == "qunbit_screen":
                result = scan(
                    a,
                    series[a],
                    book,
                    now=now,
                    signal=side,
                    cash_chf=str(D(self.cash) / 100),
                    equity_chf=str(D(equity) / 100),
                    held_units=str(D(self.held[a]) / SCALE),
                    can_buy=valuation_ok and news_open,
                    max_buy_target_pct=buy_cap(quantum, a, now) if filtered else None,
                )
                self.scored += result["candidates"]
                self.eligible += result["unique_feasible"]
                self.quantum_rejections += result["rejected"].get("quantum", 0)
                if not result["selected"]:
                    continue
                target = result["selected"]["target_fraction"]
            if (
                a in self.pending
                or not valuation_ok
                or not book.current(now)
                or side == "hold"
            ):
                continue
            if side == "buy" and not news_open:
                continue
            plan = size_order(
                book, side, target, cash=self.cash, equity=equity, held=self.held[a]
            )
            if not plan.reason:
                self.pending[a] = Intent(
                    a,
                    side,
                    now,
                    plan.qty,
                    target,
                    quantum if filtered and side == "buy" else None,
                )
                proposals.append((a, side, target, plan.qty))
        return proposals

    def settle(self, now, books, marks):
        # A non-executable snapshot leaves the instruction pending for up to 60s.
        for a, order in sorted(
            self.pending.items(),
            key=lambda pair: (pair[1].side != "sell", pair[0]),
        ):
            if now - order.at > 60:
                del self.pending[a]
                self.rejected["expired"] += 1
                continue
            if order.quantum_at_decision is not None and order.target * 100 > buy_cap(
                order.quantum_at_decision, a, now
            ):
                del self.pending[a]
                self.rejected["quantum_expired"] += 1
                continue
            book = books[a]
            buy = order.side == "buy"
            touch, size, at = (
                (book.ask, book.ask_size, book.ask_at)
                if buy
                else (book.bid, book.bid_size, book.bid_at)
            )
            if (
                at <= order.at
                or not book.current(now)
                or not all(not q or books[b].current(now) for b, q in self.held.items())
            ):
                continue
            key = (a, order.side, touch, size, at)
            last = self.last_fill.get(a)
            if key in self.used or (last and last[0:2] == (order.side, touch)):
                continue
            if last and last[0] != order.side and now - last[2] < 15:
                continue
            del self.pending[a]
            equity = self.equity(marks)
            plan = size_order(
                book,
                order.side,
                order.target,
                cash=self.cash,
                equity=equity,
                held=self.held[a],
            )
            if plan.reason:
                self.rejected[plan.reason] += 1
                continue
            qty = min(order.qty, plan.qty)
            price, gross, fee = amount(book, order.side, qty)
            signed = 1 if buy else -1
            cash = self.cash - signed * gross - fee
            new_qty = self.held[a] + signed * qty
            projected = (
                equity
                + cash
                - self.cash
                + value(new_qty, book.mid)
                - value(self.held[a], book.mid)
            )
            reason = veto(
                book=book,
                now=now,
                side=order.side,
                quantity=qty,
                held=self.held[a],
                gross=gross,
                fee=fee,
                cash=self.cash,
                equity=equity,
                projected=projected,
                peak=self.peak,
                day_open=INITIAL,
                exposure=value(new_qty, book.mid),
                halted=False,
            )
            if reason:
                self.rejected[reason] += 1
                continue
            self.cash, self.held[a] = cash, new_qty
            self.fees += fee
            self.spread += D(qty) / SCALE * abs(touch - book.mid)
            self.slip += D(qty) / SCALE * abs(price - touch)
            self.used.add(key)
            self.last_fill[a] = (order.side, touch, now)
            self.fills.append((a, order.side, qty, order.at, at, now, gross, fee))

    def summary(self, marks):
        return {
            "equity_chf": self.equity(marks) / 100,
            "net_pl_chf": (self.equity(marks) - INITIAL) / 100,
            "cash_chf": self.cash / 100,
            "inventory_units": {a: str(D(q) / SCALE) for a, q in self.held.items()},
            "buys": sum(f[1] == "buy" for f in self.fills),
            "sells": sum(f[1] == "sell" for f in self.fills),
            "fees_chf": self.fees / 100,
            "spread_paid_vs_mid_chf": round(float(self.spread), 4),
            "slippage_vs_touch_chf": round(float(self.slip), 4),
            "max_mid_drawdown_pct": round(self.worst_drawdown, 5),
            "gross_turnover_chf": sum(f[6] for f in self.fills) / 100,
            "open_instructions": len(self.pending),
            "unfilled": dict(self.rejected),
            "fill_trace_sha256": digest(self.fills),
            "max_decision_to_fill_s": round(
                max((f[5] - f[3] for f in self.fills), default=0), 3
            ),
        }


def replay(frames, ohlc, *, lag=LAG, news_open=True):
    portfolios = {name: Portfolio() for name in NAMES}
    marks, signals, trace, quantum = {}, {}, [], {}
    previous = None
    with closing(sqlite3.connect(":memory:")) as bars:
        bars.executescript(v2_bars.SCHEMA)
        for asset, rows in ohlc.items():
            for row in rows:
                end = int(row[0]) + BAR_SECONDS
                v2_bars.store(bars, OHLC_SOURCE, {asset: [(end, row[4])]}, end + lag)
        for frame in frames:
            now = frame["t"]
            if previous is not None and (
                now <= previous or stamp(now)[:10] != stamp(previous)[:10]
            ):
                raise ValueError(
                    "Esta auditoría requiere un día UTC y lecturas crecientes"
                )
            books = frame_books(frame)
            marks.update({a: b for a, b in books.items() if b.current(now)})
            closed = v2_bars.windows(bars, OHLC_SOURCE, now)
            series = {a: [r[1] for r in bars_] for a, bars_ in closed.items()}
            record = {}
            for name, portfolio in portfolios.items():
                portfolio.settle(now, books, marks)
                portfolio.drawdown(marks)
                signals_now = (
                    signals.get(name, {})
                    if previous is not None and now - previous <= MAX_SIGNAL_AGE
                    else {}
                )
                intents = (
                    portfolio.choose(
                        name, now, series, books, marks, signals_now, news_open, quantum
                    )
                    if name != "cash"
                    else []
                )
                record[name] = (
                    signals_now,
                    intents,
                    len(portfolio.fills),
                    portfolio.equity(marks),
                    portfolio.scored,
                    portfolio.eligible,
                )
            trace.append(record)
            signals = signal_table(series, books, now)
            try:
                quantum = allocation(
                    {"bars": closed, "asof": stamp(now), "source": OHLC_SOURCE}
                )[1]["allocation"]
            except ValueError:
                quantum = {}
            previous = now
    return portfolios, marks, trace


def compare(payload):
    frames, bars = payload["frames"], payload["ohlc"]
    n = len(frames)
    portfolios, marks, trace = replay(frames, bars)
    cuts = [n // 3, 2 * n // 3, n]
    segments, prefixes = [], []
    prior = 0
    for cut in cuts:
        segment = {}
        for name in NAMES:
            opening = trace[prior - 1][name][3] if prior else INITIAL
            segment[name] = {
                "net_pl_chf": (trace[cut - 1][name][3] - opening) / 100,
                "fills": trace[cut - 1][name][2]
                - (trace[prior - 1][name][2] if prior else 0),
            }
        segments.append(
            {
                "start": stamp(frames[prior]["t"]),
                "end": stamp(frames[cut - 1]["t"]),
                "results": segment,
            }
        )
        if cut < n:
            boundary = frames[cut - 1]["t"]
            truncated = {
                a: [r for r in rows if r[0] + BAR_SECONDS <= boundary]
                for a, rows in bars.items()
            }
            sub, _, prefix = replay(frames[:cut], truncated)
            identical = prefix == trace[:cut] and all(
                sub[name].fills
                == [f for f in portfolios[name].fills if f[5] <= boundary]
                for name in NAMES
            )
            if not identical:
                raise AssertionError(
                    "El futuro afectó a un prefijo de decisiones, posiciones o ejecuciones"
                )
            prefixes.append(
                {
                    "samples": cut,
                    "matched": identical,
                    "decision_trace_sha256": digest(prefix),
                }
            )
        prior = cut
    variants = []
    for lag, gate in [(0, True), (30, True), (LAG, False)]:
        alternative, alt_marks, _ = replay(frames, bars, lag=lag, news_open=gate)
        variants.append(
            {
                "assumed_bar_lag_s": lag,
                "assumed_news_open": gate,
                "net_pl_chf": {
                    a: (p.equity(alt_marks) - INITIAL) / 100
                    for a, p in alternative.items()
                },
                "fills": {a: len(p.fills) for a, p in alternative.items()},
            }
        )
    start, end = frames[0]["t"], frames[-1]["t"]
    if any(not b.current(end) for b in frame_books(frames[-1]).values()):
        raise ValueError("El libro final debe admitir una marca común y vigente")
    return {
        "start": stamp(start),
        "end": stamp(end),
        "duration_s": round(end - start, 3),
        "samples": n,
        "median_sample_gap_s": round(
            median(b["t"] - a["t"] for a, b in itertools.pairwise(frames)), 4
        ),
        "source": "Kraken WebSocket BBO muestreado y REST OHLC público de 5 minutos",
        "assets": list(PAIRS),
        "ohlc_urls": payload["urls"],
        "ohlc_retrieved_at": payload["ohlc_retrieved_at"],
        "original_bbo_gzip_sha256": payload["bbo_gzip_sha256"],
        "market_inputs_sha256": digest(payload),
        "missing_local_receipt": sum(
            "received_at" not in b for f in frames for b in f["books"].values()
        ),
        "future_or_stale_book_rejections": sum(
            not b.current(f["t"]) for f in frames for b in frame_books(f).values()
        ),
        "ohlc_bars": {
            a: {
                "warmup": sum(r[0] + BAR_SECONDS <= start for r in rs),
                "during": sum(r[0] + BAR_SECONDS > start for r in rs),
            }
            for a, rs in bars.items()
        },
        "assumptions": {
            "initial_chf": INITIAL / 100,
            "max_target_per_asset_pct": max(SIZES) * 100,
            "candles": "Cierres REST definitivos recuperados a posteriori. Se supone disponibilidad 15 s después del cierre. Se descarta la fila abierta.",
            "technical": "Qunbit ejecuta el agente técnico y el escáner real. qunbit_screen_qaoa aplica además la opinión QAOA del agente 7 de la muestra anterior y comprueba su caducidad al ejecutar. qunbit_screen permite aislar el efecto de ese techo. Todas las estrategias usan señales de la muestra anterior. Momentum compara con cinco intervalos anteriores. Cruce opera el régimen SMA(5)/SMA(20), con el punto medio vigente añadido igual que en el motor.",
            "timing": "Se decide en un libro vigente y se ejecuta en el primer libro posterior elegible con una actualización del lado negociado posterior a la orden, hasta 60 s. Cantidad limitada por plan inicial, efectivo, objetivo y liquidez observada. Riesgo, costes y rotación comunes.",
            "costs": {
                "taker_pct": float(FEE * 100),
                "min_fee_chf": MIN_FEE_CENTS / 100,
                "adverse_slippage_pct": float(SLIPPAGE * 100),
                "spread": "Compra al ask y venta al bid observados, antes del deslizamiento.",
            },
            "valuation": "Cartera continua marcada al punto medio, sin liquidación obligada. Las variaciones de los tres tramos suman el P/L total.",
            "news": "La captura carece del estado de noticias, se ensayan las puertas siempre abierta y siempre cerrada. La latencia exacta de publicación OHLC y los eventos entre muestras son desconocidos.",
            "scope": "Comparación retrospectiva de una incidencia de 35 minutos. Sin ajuste de parámetros, validación de rentabilidad, impacto más allá del primer nivel ni atribución a la cuenta del titular.",
            "quantum_hardware": "El perfil qunbit_screen_qaoa usa el simulador de estado local en CPU para esta investigación. La muestra carece de resultados de QPU físico. Con el perfil que requiere hardware y 10.000 CHF iniciales en efectivo, no hay dictámenes físicos válidos para autorizar compras o ventas durante esta captura.",
        },
        "results": {a: p.summary(marks) for a, p in portfolios.items()},
        "qunbit_candidates": portfolios["qunbit_screen_qaoa"].scored,
        "qunbit_candidates_rejected_by_quantum": portfolios[
            "qunbit_screen_qaoa"
        ].quantum_rejections,
        "qunbit_feasible_intents_summed_over_frames": portfolios[
            "qunbit_screen_qaoa"
        ].eligible,
        "trace_sha256": digest(trace),
        "segments": segments,
        "prefix_checks": prefixes,
        "sensitivity": variants,
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--capture",
        type=Path,
        help="Empaquetar estos BBO públicos con las velas históricas de Kraken",
    )
    cli.add_argument("--inputs", type=Path, default=INPUT)
    cli.add_argument("--report", type=Path, default=REPORT)
    args = cli.parse_args()
    if args.capture:
        freeze(args.capture, args.inputs)
    result = compare(json.loads(gzip.decompress(args.inputs.read_bytes())))
    args.report.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for name, p in result["results"].items():
        print(
            f"{name}: {p['buys']} compras / {p['sells']} ventas; P/L {p['net_pl_chf']:.2f} CHF"
        )
