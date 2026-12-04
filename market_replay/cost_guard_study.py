"""Chronological, isolated comparison of the paper entry rule on public spot candles."""

import argparse
import base64
import gzip
import hashlib
import itertools
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from decimal import Decimal as D
from pathlib import Path
from statistics import median
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from agents.analysts import technical
from paper_trading import v2_opportunities, v2_sizing
from paper_trading.v2_market import SCALE, Book, FixedEndpoint, stamp
from paper_trading.v2_opportunities import scan
from paper_trading.v2_risk import veto
from paper_trading.v2_sizing import amount, value

PRODUCTS = {
    "BTC": "XXBTZUSD",
    "ETH": "XETHZUSD",
    "SOL": "SOLUSD",
    "XRP": "XXRPZUSD",
    "DOGE": "XDGUSD",
    "ADA": "ADAUSD",
}
SCENARIOS = {
    "paper_10bp": {"fee_bp": 10, "full_spread_bp": 10, "slippage_bp": 5},
    "sensitivity_40bp": {"fee_bp": 40, "full_spread_bp": 30, "slippage_bp": 5},
    "sensitivity_80bp": {"fee_bp": 80, "full_spread_bp": 30, "slippage_bp": 5},
}
INITIAL = 1_000_000  # USD cents
INTERVAL = 300
URL = "https://api.kraken.com/0/public/OHLC"
REPORT = Path(__file__).resolve().parents[1] / "docs/COST_GUARD_STUDY.json"


def canonical(x):
    return json.dumps(
        x, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()


def frozen_inputs():
    cutoff = int(time.time() // INTERVAL) * INTERVAL

    def fetch(item):
        symbol, market = item
        url = URL + "?" + urlencode({"pair": market, "interval": 5})
        req = Request(url, headers={"User-Agent": "Qunbit/1.1 public research"})
        with build_opener(FixedEndpoint()).open(req, timeout=12) as res:
            data = res.read(900001)
        received = time.time()
        if len(data) > 900000:
            raise ValueError("Oversized OHLC response")
        raw = json.loads(data)
        if raw["error"]:
            raise ValueError((market, raw["error"]))
        # Kraken documents the last row as the still-open interval.
        candles = [r for r in raw["result"][market][:-1] if r[0] + INTERVAL <= cutoff]
        if len(candles) < 600 or any(r[0] % INTERVAL for r in candles):
            raise ValueError(f"{market}: insufficient history")
        if any(b[0] <= a[0] for a, b in itertools.pairwise(candles)):
            raise ValueError("Nonmonotonic venue history")
        for r in candles:
            o, h, l, c, vol = (D(r[i]) for i in (1, 2, 3, 4, 6))
            if (
                not all(x.is_finite() for x in (o, h, l, c, vol))
                or not 0 < l <= min(o, c) <= max(o, c) <= h
                or vol < 0
                or int(r[7]) < 0
            ):
                raise ValueError("Invalid public candle")
        return symbol, {
            "market": market,
            "url": url,
            "received_at": stamp(received),
            "candles": candles,
        }

    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = dict(pool.map(fetch, PRODUCTS.items()))
    return {"cutoff_utc": stamp(cutoff), "venues": rows}


def archive_inputs(data):
    raw = canonical(data)
    return {
        "encoding": "base64+gzip",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "data": base64.b64encode(gzip.compress(raw, mtime=0)).decode(),
    }


def unpack(blob):
    raw = gzip.decompress(base64.b64decode(blob["data"], validate=True))
    if hashlib.sha256(raw).hexdigest() != blob["sha256"]:
        raise ValueError("Public input digest mismatch")
    return json.loads(raw)


def make_book(mid, depth, t, spread):
    half = D(spread) / 20000
    return Book(mid * (1 - half), mid * (1 + half), depth, depth, t, t, t)


def historical_sizing(*args, **kwargs):
    # This experiment predates the live pre-buy check of full inventory exit depth.
    # Report the terminal depth separately, as stipulated by the archived protocol.
    kwargs["require_exit_depth"] = False
    return v2_sizing.size_order(*args, **kwargs)


class Wallet:
    def __init__(self):
        self.cash = self.peak = self.day_open = INITIAL
        self.day = None
        self.units = dict.fromkeys(PRODUCTS, 0)
        self.flow = Counter()
        self.fees = Counter()
        self.drag = Counter()
        self.rejections = Counter()
        self.fills = []
        self.worst_dd = 0.0
        self.gross = 0

    def equity(self, marks):
        return self.cash + sum(value(self.units[a], p) for a, p in marks.items())

    def mark(self, marks, t):
        equity = self.equity(marks)
        self.peak = max(self.peak, equity)
        self.worst_dd = max(self.worst_dd, 100 * (1 - equity / self.peak))
        day = stamp(t)[:10]
        if day != self.day:
            self.day = day
            self.day_open = equity

    def settle(self, pending, rows, open_marks, t, cost, *, fill_participation=None,
               participation_volume=None):
        cash_for_buys = self.cash
        fill_at = t if fill_participation is None else t + INTERVAL
        for a, order in sorted(
            pending.items(), key=lambda x: (x[1]["side"] != "sell", x[0])
        ):
            if not rows[a][7] or rows[a][0] != t:
                self.rejections["no_open_trade"] += 1
                continue
            side = order["side"]
            n = order["qty"]
            if fill_participation is not None:
                volume = (participation_volume(a, rows[a]) if participation_volume
                          else D(rows[a][6]))
                cap = int(volume * fill_participation * SCALE)
                n = min(n, cap)
                if not n:
                    self.rejections["no_participating_volume"] += 1
                    continue
            b = make_book(open_marks[a], order["depth"], fill_at, cost["full_spread_bp"])
            _px, gross, fee = amount(b, side, n)
            eq = self.equity(open_marks)
            sign = 1 if side == "buy" else -1
            reason = veto(
                book=b,
                now=fill_at,
                side=side,
                quantity=n,
                held=self.units[a],
                gross=gross,
                fee=fee,
                cash=self.cash if fill_participation is None else min(self.cash, cash_for_buys),
                equity=eq,
                projected=eq + sign * (value(n, b.mid) - gross) - fee,
                peak=self.peak,
                day_open=self.day_open,
                exposure=value(self.units[a] + sign * n, b.mid),
                halted=False,
            )
            if reason:
                self.rejections[reason] += 1
                continue
            self.units[a] += sign * n
            delta = -sign * gross - fee
            self.cash += delta
            if side == "buy":
                cash_for_buys += delta
            self.flow[a] += delta
            self.fees[a] += fee
            self.drag[a] += sign * (gross - value(n, b.mid))
            self.gross += gross
            self.fills.append([fill_at, a, side, n, gross, fee, order["from_close"]])
        assert self.cash >= 0 and min(self.units.values()) >= 0

    def summary(self, marks, depths, t, cost):
        net = {}
        inventory_liquidity = {}
        closing_cost = 0
        for a, n in self.units.items():
            net[a] = self.flow[a]
            if n:
                inventory_liquidity[a] = (
                    round(float(D(n) / SCALE / depths[a]), 3) if depths[a] > 0 else None
                )
                b = make_book(marks[a], depths[a], t, cost["full_spread_bp"])
                _, gross, fee = amount(b, "sell", n)
                net[a] += gross - fee
                closing_cost += value(n, marks[a]) - gross + fee
        mid = self.equity(marks)
        assert sum(net.values()) == mid - INITIAL - closing_cost
        return {
            "liquidation_net_pl_usd": sum(net.values()) / 100,
            "ending_marked_pl_usd": (mid - INITIAL) / 100,
            "estimated_final_exit_cost_usd": closing_cost / 100,
            "inventory_multiple_of_final_modeled_depth": inventory_liquidity,
            "max_marked_drawdown_pct": round(self.worst_dd, 5),
            "turnover_usd": self.gross / 100,
            "fees_paid_usd": sum(self.fees.values()) / 100,
            "modeled_spread_slippage_and_rounding_usd": sum(self.drag.values()) / 100,
            "buys": sum(x[2] == "buy" for x in self.fills),
            "sells": sum(x[2] == "sell" for x in self.fills),
            "net_pl_by_market_usd": {a: n / 100 for a, n in net.items()},
            "execution_rejections": dict(self.rejections),
            "fill_trace_sha256": hashlib.sha256(canonical(self.fills)).hexdigest(),
        }


def align(data):
    maps = {a: {r[0]: r for r in data["venues"][a]["candles"]} for a in PRODUCTS}
    times = sorted(set.intersection(*(set(m) for m in maps.values())))
    if len(times) < 600 or any(b - a != INTERVAL for a, b in itertools.pairwise(times)):
        raise ValueError(
            "Study requires a continuous common interval: do not skip gaps or forward-fill them."
        )
    return times, {a: [m[t] for t in times] for a, m in maps.items()}


def simulate(times, rows, start, end, rule, cost, *, fill_participation=None, previous_closes=31,
             participation_volume=None):
    if participation_volume is not None and fill_participation is None:
        raise ValueError("A volume source requires a participation limit")
    if fill_participation is not None and not 0 < fill_participation <= 1:
        raise ValueError("Participation must be positive and at most one")
    if not 0 < previous_closes <= start:
        raise ValueError("Insufficient warmup for the requested number of previous closes")
    wallet = Wallet()
    pending = {}
    statistics = Counter()
    decisions = []
    first_decision = None
    with ExitStack() as context:
        # This is an isolated CLI process. The live server and account are not imported.
        context.enter_context(patch.object(v2_opportunities, "size_order", historical_sizing))
        context.enter_context(patch.object(v2_sizing, "FEE", D(cost["fee_bp"]) / 10000))
        context.enter_context(
            patch.object(v2_sizing, "SLIPPAGE", D(cost["slippage_bp"]) / 10000)
        )
        for i in range(start, end):
            t = times[i]
            close_at = t + INTERVAL
            present = {a: rs[i] for a, rs in rows.items()}
            opens = {a: D(bar[1]) for a, bar in present.items()}
            wallet.mark(opens, t)
            wallet.settle(pending, present, opens, t, cost, fill_participation=fill_participation,
                          participation_volume=participation_volume)
            pending = {}
            marks = {a: D(bar[4]) for a, bar in present.items()}
            wallet.mark(marks, close_at if fill_participation is not None else close_at - 0.001)
            depths = {
                a: D(".005") * median(D(bar[6]) for bar in rs[i - 11 : i + 1])
                for a, rs in rows.items()
            }
            if rule == "cash":
                continue
            equity = wallet.equity(marks)
            for a, rs in rows.items():
                if depths[a] <= 0 or present[a][7] == 0:
                    continue
                history = [float(bar[4]) for bar in rs[i - previous_closes : i]]
                book = make_book(marks[a], depths[a], close_at, cost["full_spread_bp"])
                intent = technical({"history": {a: history + [float(book.mid)]}})[1][
                    "signals"
                ][a]
                found = scan(
                    a,
                    history,
                    book,
                    now=close_at,
                    signal=intent,
                    cash_chf=wallet.cash / 100,
                    equity_chf=equity / 100,
                    held_units=str(D(wallet.units[a]) / SCALE),
                    can_buy=True,
                    max_buy_target_pct=12,
                    committee_factor=1,
                    cost_guard=rule == "guard",
                )
                statistics["candidate_configurations"] += found["candidates"]
                statistics["unique_feasible"] += found["unique_feasible"]
                choice = found["selected"]
                if choice and choice["side"] not in ("buy", "sell"):
                    raise ValueError("Selected order has an invalid side")
                decisions.append(
                    (
                        close_at,
                        a,
                        choice["side"] if choice else intent,
                        found["unique_feasible"],
                        choice["quantity"] if choice else None,
                    )
                )
                if not choice:
                    continue
                # The next row has not yet been read. The decision uses the venue close
                # and the opening price at the next interval supplies the modeled fill.
                pending[a] = {
                    "side": choice["side"],
                    "qty": int(D(choice["quantity"]) * SCALE),
                    "depth": depths[a],
                    "from_close": close_at,
                }
                statistics["selected"] += 1
                if first_decision is None:
                    first_decision = close_at
        out = wallet.summary(marks, depths, close_at, cost)
    if wallet.fills:
        fill_delay = 0 if fill_participation is None else INTERVAL
        assert all(t == decision_t + fill_delay for t, _, _, _, _, _, decision_t in wallet.fills)
    return dict(
        out,
        first_decision_utc=stamp(first_decision) if first_decision else None,
        selected_without_next_open=len(pending),
        research_counts=dict(statistics),
        decision_trace_sha256=hashlib.sha256(canonical(decisions)).hexdigest(),
    ), {"fills": wallet.fills, "decisions": decisions}


def study(data):
    times, rows = align(data)
    split = len(times) // 3
    halfway = split + (len(times) - split) // 2
    intervals = {
        "full_holdout": (split, len(times)),
        "first_half": (split, halfway),
        "second_half": (halfway, len(times)),
    }
    result = {}
    for label, cost in SCENARIOS.items():
        comparison = {}
        for rule in ("legacy", "guard", "cash"):
            runs = {}
            tapes = {}
            for fold, (start, end) in intervals.items():
                # Remove the future from memory in the shorter replay. This checks that
                # decisions in the prefix are reproduced without accessing later rows.
                runs[fold], tapes[fold] = simulate(
                    times[:end],
                    {a: rs[:end] for a, rs in rows.items()},
                    start,
                    end,
                    rule,
                    cost,
                )
            for trace in ("fills", "decisions"):
                boundary = times[halfway]
                if tapes["first_half"][trace] != [
                    f for f in tapes["full_holdout"][trace]
                    if (f[0] <= boundary if trace == "decisions" else f[0] < boundary)
                ]:
                    raise ValueError(f"Prefix-invariance failed for {trace}")
            comparison[rule] = runs
        result[label] = comparison
    return {
        "currency": "USD",
        "initial_cash_usd": INITIAL / 100,
        "venue": "Kraken spot",
        "universe": PRODUCTS,
        "scenarios": SCENARIOS,
        "first_candle_open": stamp(times[0]),
        "last_candle_close": stamp(times[-1] + INTERVAL),
        "archive_captured_at": {a: r["received_at"] for a, r in data["venues"].items()},
        "completed_count_by_pair": {
            a: len(r["candles"]) for a, r in data["venues"].items()
        },
        "protocol": {
            "fixed_universe_before_download": True,
            "parameters_fixed_before_results": True,
            "warmup_candles": split,
            "holdout_candles": len(times) - split,
            "intervals": {
                k: {
                    "first_open": stamp(times[start]),
                    "last_close": stamp(times[end - 1] + INTERVAL),
                    "candles": end - start,
                }
                for k, (start, end) in intervals.items()
            },
            "fee_minimum_usd": 0.05,
            "depth_model_fraction": 0.005,
            "depth_lookback": 12,
            "pricing": "The just-closed candle enters the signal once. The selected side can fill at the immediate next candle open with modeled bid/ask and slippage. An untraded next candle cancels the order.",
            "historical_sizing": "Reconstructs the original study before the later production exit-depth check. Estimated terminal sales are subject to the reported inventory to depth ratio.",
            "comparison": "Same shared unlevered $10,000 portfolio, signal, risk veto, quantities, deductions and close-to-next-open chronology; committee factor fixed at one and no historical news/QPU claimed.",
            "liquidation": "Estimated net mark after sale of all residual units at final modeled bid, sell slippage and fee. No extra actual fill counted.",
            "prefix_invariance": True,
        },
        "results": result,
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    source = cli.add_mutually_exclusive_group()
    source.add_argument(
        "--refresh", action="store_true", help="Fetch a new public rolling sample"
    )
    source.add_argument(
        "--inputs", type=Path, help="Use an already frozen compressed input object"
    )
    cli.add_argument("--output", type=Path, default=REPORT)
    args = cli.parse_args()
    if args.refresh or args.inputs:
        blob = (
            archive_inputs(frozen_inputs())
            if args.refresh
            else json.loads(args.inputs.read_text(encoding="utf-8"))
        )
        blob = blob.get("public_inputs", blob)
        report = study(unpack(blob))
        report["public_inputs"] = blob
        args.output.write_text(
            json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    else:
        saved = json.loads(args.output.read_text(encoding="utf-8"))
        report = study(unpack(saved.pop("public_inputs")))
        if canonical(report) != canonical(saved):
            raise SystemExit("La réplica y el informe archivado difieren.")
    print(
        json.dumps(
            {
                scenario: {
                    rule: folds["full_holdout"]["liquidation_net_pl_usd"]
                    for rule, folds in arms.items()
                }
                for scenario, arms in report["results"].items()
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
