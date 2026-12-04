"""Reproduce the registered Kraken residual momentum development comparison."""

import argparse
import gzip
import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from statistics import fmean
from urllib.parse import urlencode

from market_replay import diversified_study as source
from market_replay.diversified_robustness import bootstrap, fetch
from market_replay.weekly_trend_study import PAIRS
from strategies.diversified import WEEK

ALTS = sorted(set(PAIRS) - {"BTC"})
START = int(datetime(2022, 2, 3, tzinfo=UTC).timestamp())
END = int(datetime(2024, 12, 26, tzinfo=UTC).timestamp())
FIRST = START - 32 * WEEK
DOCS = source.ROOT / "docs"
ARCHIVE = DOCS / "MOMENTUM_RESIDUAL_ENTRADA.json.gz"
PROTOCOL = DOCS / "MOMENTUM_RESIDUAL_PROTOCOLO.md"
REPORT = DOCS / "MOMENTUM_RESIDUAL_RESULTADOS.json"
FX_ARCHIVE_SHA = "e1f58ddbee537e18b5455aaa7c7d81b10a9cb83cf0163d709e20ee7b0992a14b"


def sha(content):
    return hashlib.sha256(content).hexdigest()


def cropped(rows, pair, url, received):
    candles = [row for row in rows if FIRST <= row[0] < END]
    liquidation = next(row for row in rows if row[0] == END and int(row[7]) > 0)
    return {
        "pair": pair,
        "url": url,
        "received_at": received,
        "candles": candles,
        "liquidation_open": [END, liquidation[1]],
    }


def capture():
    def retrieve(item):
        symbol, pair = item
        url = "https://api.kraken.com/0/public/OHLC?" + urlencode(
            {"pair": pair, "interval": 10080, "since": FIRST}
        )
        body = fetch(url)
        if body["error"]:
            raise ValueError(f"{pair}: {body['error']}")
        return symbol, cropped(
            body["result"][pair][:-1], pair, url, source.utc(time.time())
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        markets = dict(pool.map(retrieve, PAIRS.items()))
    archive = source.ARCHIVE.read_bytes()
    if sha(archive) != FX_ARCHIVE_SHA:
        raise ValueError("The frozen USD/CHF source changed")
    fx = json.loads(gzip.decompress(archive))["USDCHF"]
    markets["FX"] = cropped(fx["candles"], fx["pair"], fx["url"], fx["received_at"])
    return {"markets": markets, "sha256": sha(source.encode(markets))}


def unpack(blob):
    markets = blob["markets"]
    if blob["sha256"] != sha(source.encode(markets)) or set(markets) != {*PAIRS, "FX"}:
        raise ValueError("Unexpected archive content")
    tape = {}
    for symbol, expected in {**PAIRS, "FX": "USDCHF"}.items():
        data = markets[symbol]
        rows = source.index_rows(data["candles"])
        if data["pair"] != expected or set(rows) != set(range(FIRST, END, WEEK)):
            raise ValueError(f"Incomplete or mismatched series: {symbol}")
        t, value = data["liquidation_open"]
        if t != END or not math.isfinite(float(value)) or float(value) <= 0:
            raise ValueError(f"Invalid liquidation open: {symbol}")
        # Only the opening print of the liquidation week belongs to this experiment.
        rows[t] = (float(value), None, None)
        tape[symbol] = rows
    return tape


def scores(market, asset):
    if len(market) != 30 or len(asset) != 30:
        raise ValueError("The fit and score require 26 + 4 weekly returns")
    x, y = market[:26], asset[:26]
    xm, ym = fmean(x), fmean(y)
    variance = sum((v - xm) ** 2 for v in x)
    if variance <= 0:
        raise ValueError("A constant BTC series cannot identify a slope")
    slope = sum((a - xm) * (b - ym) for a, b in zip(x, y, strict=True)) / variance
    intercept = ym - slope * xm
    raw = sum(asset[26:])
    residual = raw - 4 * intercept - slope * sum(market[26:])
    return raw, residual


def ranked(tape, execution):
    # A weekly row is keyed by its opening. The last close belongs to row t - 2 weeks.
    times = range(execution - 32 * WEEK, execution - WEEK, WEEK)

    def returns(symbol):
        closes = [tape[symbol][t][1] for t in times]
        return [math.log(b / a) for a, b in pairwise(closes)]

    market = returns("BTC")
    by_asset = {a: scores(market, returns(a)) for a in ALTS}
    return {
        name: sorted(ALTS, key=lambda a: (-by_asset[a][i], a))[:2]
        for i, name in enumerate(("total", "residual"))
    }


def mark(tape, at, field, units):
    fx = tape["FX"][at][field]
    return {a: units[a] * tape[a][at][field] * fx for a in ALTS}


def execute(tape, at, units, cash, requested, cost):
    fx = tape["FX"][at][0]
    balances = mark(tape, at, 0, units)
    equity = cash + sum(balances.values())
    invested = sum(balances.values())
    usd_left = 0.01 * tape["FX"][at - WEEK][2]
    fills = []
    for a in sorted(ALTS, key=lambda a: (requested[a] > 0, a)):
        delta = requested[a]
        if delta == 0:
            continue
        usd = tape[a][at][0]
        price = usd * fx
        factor = 1 + cost if delta > 0 else 1 - cost
        cap = min(0.01 * tape[a][at - WEEK][2], usd_left / (usd * factor))
        if delta > 0:
            cap = min(
                cap,
                cash / (price * factor**2),
                (0.20 * equity - invested) / price,
                (0.10 * equity - balances[a]) / price,
            )
        else:
            cap = min(cap, units[a])
        quantity = math.copysign(min(abs(delta), max(0, cap)), delta)
        if quantity == 0:
            continue
        gross = quantity * price
        transacted = gross * factor**2
        cash -= transacted
        units[a] += quantity
        invested += gross
        usd_left -= abs(quantity) * usd * factor
        fills.append((a, quantity, abs(gross), abs(transacted - gross)))
    if cash < -1e-8 or usd_left < -1e-8 or min(units.values()) < -1e-12:
        raise ArithmeticError("Unfunded trade or exceeded shared FX capacity")
    return cash, fills


def portfolio(tape, schedule, policy, bps):
    cash = peak = previous = source.CAPITAL
    units = dict.fromkeys(ALTS, 0.0)
    annual, exposures, path, fills = {}, [], [], []
    drawdown = peak_single = 0.0
    for t in range(START, END + WEEK, WEEK):
        if t == END:
            requested = {a: -units[a] for a in ALTS}
        elif t in schedule:
            seen = t - 2 * WEEK
            signal_equity = cash + sum(mark(tape, seen, 1, units).values())
            if policy == "equal":
                weights = dict.fromkeys(ALTS, 0.04)
            else:
                weights = dict.fromkeys(schedule[t][policy], 0.10)
            requested = {
                a: weights.get(a, 0)
                * signal_equity
                / (tape[a][seen][1] * tape["FX"][seen][1])
                - units[a]
                for a in ALTS
            }
        else:
            requested = dict.fromkeys(ALTS, 0.0)
        cash, trades = execute(tape, t, units, cash, requested, bps / 10_000)
        fills.extend(trades)
        invested = mark(tape, t, 0, units)
        equity = cash + sum(invested.values())
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        peak_single = max(peak_single, max(invested.values()) / equity)
        exposures.append(sum(invested.values()) / equity)
        path.append(equity)
        year = datetime.fromtimestamp(t, UTC).year
        annual[year] = annual.get(year, 0.0) + equity - previous
        previous = equity
    if any(v > 1e-12 for v in units.values()):
        raise ValueError("The final sale could not clear within the capacity limits")
    report = {
        "pnl_chf": round(cash - source.CAPITAL, 2),
        "orders": len(fills),
        "turnover_chf": round(sum(r[2] for r in fills), 2),
        "friction_chf": round(sum(r[3] for r in fills), 2),
        "max_weekly_drawdown_pct": round(100 * drawdown, 4),
        "max_asset_exposure_pct": round(100 * peak_single, 4),
        "max_gross_exposure_pct": round(100 * max(exposures), 4),
        "mean_opening_exposure_pct": round(100 * fmean(exposures[:-1]), 4),
        "annual_pnl_chf": {str(y): round(p, 2) for y, p in annual.items()},
    }
    # Charge the initial opening costs to the first actual weekly holding interval.
    return report, [source.CAPITAL, *path[1:]]


def study(blob):
    tape = unpack(blob)
    schedule = {t: ranked(tape, t) for t in range(START, END, 4 * WEEK)}
    comparison = {}
    for bps in (60, 100):
        cases = {
            p: portfolio(tape, schedule, p, bps) for p in ("residual", "total", "equal")
        }
        metrics = {p: report for p, (report, path) in cases.items()}
        metrics["cash"] = {"pnl_chf": 0.0}
        primary = bootstrap(cases["residual"][1], cases["total"][1])
        gaps = {
            p: round(metrics["residual"]["pnl_chf"] - metrics[p]["pnl_chf"], 2)
            for p in ("total", "equal", "cash")
        }
        comparison[str(bps)] = {
            "portfolios": metrics,
            "residual_excess_chf": gaps,
            "paired_vs_total": primary,
        }
    base = comparison["60"]["portfolios"]
    better_years = sum(
        v > base["total"]["annual_pnl_chf"][y]
        for y, v in base["residual"]["annual_pnl_chf"].items()
    )
    passed = (
        all(min(v["residual_excess_chf"].values()) > 0 for v in comparison.values())
        and better_years >= 2
        and comparison["60"]["paired_vs_total"]["percentile_95_pct"][0] > 0
    )
    return {
        "candidate_count": 1,
        "development_only": True,
        "capital_chf": source.CAPITAL,
        "input_sha256": blob["sha256"],
        "protocol_sha256": sha(PROTOCOL.read_text("utf-8").encode()),
        "first_execution": source.utc(START),
        "liquidation": source.utc(END),
        "decisions": len(schedule),
        "different_selections": sum(
            set(s["total"]) != set(s["residual"]) for s in schedule.values()
        ),
        "choices": {source.utc(t): pair for t, pair in schedule.items()},
        "scenarios_bps_per_leg": comparison,
        "base_years_ahead_of_total": better_years,
        "qualifies_for_new_study": passed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.capture:
        blob = capture()
        unpack(blob)
        with ARCHIVE.open("xb") as file:
            file.write(gzip.compress(source.encode(blob), mtime=0))
        return
    result = study(json.loads(gzip.decompress(ARCHIVE.read_bytes())))
    output = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")


if __name__ == "__main__":
    main()
