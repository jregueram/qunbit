"""Reproduce the registered no-trade band comparison on the frozen development tape."""

import argparse
import gzip
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean

from market_replay import residual_momentum as replay
from market_replay.diversified_robustness import bootstrap

PROTOCOL = replay.DOCS / "BANDA_REEQUILIBRIO_PROTOCOLO.md"
INPUT_SHA = "430a73187f4dc20aeada398027e6f9cbd585a375aaae53b2627431ecbe9b9384"
TARGET = 0.04
GAMMA = 3
BASE_COST = 0.006
SPREAD = 1 - ((1 - BASE_COST) / (1 + BASE_COST)) ** 2
HALF_WIDTH = (3 * TARGET**2 * (1 - TARGET) ** 2 * SPREAD / (4 * GAMMA)) ** (1 / 3)
ARMS = ("band", "periodic", "matched", "cash")
CAPITAL = replay.source.CAPITAL
ASSETS = replay.ALTS


def band_target(weight):
    return max(TARGET - HALF_WIDTH, min(TARGET + HALF_WIDTH, weight))


def requests(tape, t, units, cash, policy, matched_gross=None):
    seen = t - 2 * replay.WEEK
    prices = {a: tape[a][seen][1] * tape["FX"][seen][1] for a in ASSETS}
    equity = cash + sum(units[a] * price for a, price in prices.items())
    weights = {a: units[a] * price / equity for a, price in prices.items()}
    if policy == "band" and t != replay.START:
        targets = {a: band_target(w) for a, w in weights.items()}
    elif policy == "matched" and t != replay.START:
        targets = dict.fromkeys(ASSETS, matched_gross / len(ASSETS))
    else:
        targets = dict.fromkeys(ASSETS, TARGET)
    order = {
        a: 0.0 if targets[a] == weights[a] else targets[a] * equity / prices[a] - units[a]
        for a in ASSETS
    }
    return order, sum(targets.values())


def run_arm(tape, policy, bps, matched=None):
    if policy not in ARMS:
        raise ValueError(f"Unknown policy: {policy}")
    cash = peak = previous = CAPITAL
    units = dict.fromkeys(ASSETS, 0.0)
    schedule, yearly = {}, {}
    path, exposure, fills = [], [], []
    limited = requested_count = 0
    peak_asset = drawdown = 0.0
    for t in range(replay.START, replay.END + replay.WEEK, replay.WEEK):
        order = dict.fromkeys(ASSETS, 0.0)
        if t == replay.END:
            order = {a: -q for a, q in units.items()}
        elif policy != "cash" and (t - replay.START) % (4 * replay.WEEK) == 0:
            gross = matched[t] if policy == "matched" else None
            order, schedule[t] = requests(tape, t, units, cash, policy, gross)
        cash, trades = replay.execute(tape, t, units, cash, order, bps / 10_000)
        filled = {a: qty for a, qty, _, _ in trades}
        requested_count += sum(q != 0.0 for q in order.values())
        limited += sum(
            abs(q) > 0 and not math.isclose(filled.get(a, 0.0), q, rel_tol=1e-10, abs_tol=1e-12)
            for a, q in order.items()
        )
        fills.extend(trades)
        values = replay.mark(tape, t, 0, units)
        equity = cash + sum(values.values())
        exposure.append(sum(values.values()) / equity)
        peak_asset = max(peak_asset, max(values.values()) / equity)
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        path.append(equity)
        year = str(datetime.fromtimestamp(t, UTC).year)
        yearly[year] = yearly.get(year, 0) + equity - previous
        previous = equity
    if any(v > 1e-12 for v in units.values()):
        raise ValueError("Final liquidation incomplete under the common volume limits")
    metrics = {
        "pnl_chf": round(cash - CAPITAL, 2),
        "annual_pnl_chf": {y: round(p, 2) for y, p in yearly.items()},
        "turnover_chf": round(sum(r[2] for r in fills), 2),
        "friction_chf": round(sum(r[3] for r in fills), 2),
        "mean_opening_exposure_pct": round(100 * fmean(exposure[:-1]), 4),
        "max_gross_exposure_pct": round(100 * max(exposure), 4),
        "max_asset_exposure_pct": round(100 * peak_asset, 4),
        "max_weekly_drawdown_pct": round(100 * drawdown, 4),
        "nonzero_requests": requested_count,
        "limited_requests": limited,
        "orders": len(fills),
        "liquidated": True,
    }
    return metrics, [CAPITAL, *path[1:]], schedule


def study(blob):
    if blob["sha256"] != INPUT_SHA:
        raise ValueError("Input differs from the preregistered archive")
    tape = replay.unpack(blob)
    scenarios = {}
    for bps in (60, 100):
        band = run_arm(tape, "band", bps)
        cases = {"band": band, **{p: run_arm(tape, p, bps, band[2]) for p in ARMS[1:]}}
        metrics = {p: result[0] for p, result in cases.items()}
        candidate, center = metrics["band"], metrics["periodic"]
        differences = {
            p: round(candidate["pnl_chf"] - metrics[p]["pnl_chf"], 2) for p in ARMS[1:]
        }
        scenarios[str(bps)] = {
            "portfolios": metrics,
            "candidate_excess_chf": differences,
            "paired_vs_periodic": bootstrap(band[1], cases["periodic"][1]),
            "dominates_controls": min(differences.values()) > 0,
            "reduced_turnover_and_cost": (
                candidate["turnover_chf"] < center["turnover_chf"]
                and candidate["friction_chf"] < center["friction_chf"]
            ),
            "no_worse_drawdown": (
                candidate["max_weekly_drawdown_pct"] <= center["max_weekly_drawdown_pct"]
            ),
        }
    central = scenarios["60"]
    years = sum(v > central["portfolios"]["periodic"]["annual_pnl_chf"][y]
                for y, v in central["portfolios"]["band"]["annual_pnl_chf"].items())
    passed = all(
        case["dominates_controls"] and case["reduced_turnover_and_cost"] and case["no_worse_drawdown"]
        for case in scenarios.values()
    ) and years >= 2 and central["paired_vs_periodic"]["percentile_95_pct"][0] > 0
    return {
        "candidate_count": 1,
        "development_only": True,
        "protocol_sha256": replay.sha(PROTOCOL.read_text("utf-8").encode()),
        "input_sha256": blob["sha256"],
        "capital_chf": CAPITAL,
        "symbols": ASSETS,
        "first_execution": replay.source.utc(replay.START),
        "liquidation": replay.source.utc(replay.END),
        "half_width_fraction": HALF_WIDTH,
        "years_ahead_of_periodic_at_base_cost": years,
        "scenarios_bps_per_leg": scenarios,
        "qualifies_for_independent_study": passed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = study(json.loads(gzip.decompress(replay.ARCHIVE.read_bytes())))
    output = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    else:
        print(output, end="")


if __name__ == "__main__":
    main()
