"""Leave-one-out, paired block bootstrap and cross-venue CHF replay on frozen public prices."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
from pathlib import Path
import random
from statistics import fmean
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from market_replay import diversified_study as original
from strategies.diversified import (
    ASSETS,
    BASE_FRICTION,
    LEGS,
    LIMITS,
    WEEK,
    WINDOW,
    allocation_problem,
)

DAY = 86400
ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/DIVERSIFIED_BINANCE_INPUT_2026-11-30.json.gz"
REPORT = ROOT / "docs/DIVERSIFIED_ROBUSTNESS.json"
PROTOCOL = ROOT / "docs/DIVERSIFIED_ROBUSTNESS_PROTOCOL.md"
START_FETCH = int(datetime(2019, 12, 26, tzinfo=timezone.utc).timestamp())
END = int(original.END)


def fetch(url):
    with urlopen(
        Request(url, headers={"User-Agent": "Qunbit/weekly-venue-research"}), timeout=15
    ) as result:
        body = result.read(600001)
    if len(body) > 600000:
        raise ValueError("Oversized venue response")
    return json.loads(body)


def freeze_asset(asset):
    pair = asset + "USDT"
    start = START_FETCH
    result, urls = [], []
    while start < END:
        url = "https://api.binance.com/api/v3/klines?" + urlencode(
            dict(
                symbol=pair,
                interval="1d",
                startTime=start * 1000,
                endTime=END * 1000 - 1,
                limit=1000,
            )
        )
        page = fetch(url)
        if not isinstance(page, list):
            raise ValueError("Binance did not return spot candles")
        urls.append(url)
        if not page:
            break
        if page[0][0] < start * 1000 or page[-1][0] >= END * 1000:
            raise ValueError("Venue returned dates outside the query")
        result.extend(page)
        start = page[-1][0] // 1000 + DAY
    return asset, dict(
        pair=pair,
        urls=urls,
        received_at=original.utc(time.time()),
        rows=result,
        sha256=hashlib.sha256(original.encode(result)).hexdigest(),
    )


def capture():
    with ThreadPoolExecutor(max_workers=3) as pool:
        data = dict(pool.map(freeze_asset, ASSETS))
    url = "https://api.kraken.com/0/public/OHLC?pair=USDTCHF&interval=10080"
    body = fetch(url)
    if body["error"]:
        raise ValueError(body["error"])
    rows = [r for r in body["result"]["USDTCHF"][:-1] if r[0] + WEEK <= END]
    data["FX"] = dict(
        pair="USDTCHF",
        urls=[url],
        rows=rows,
        received_at=original.utc(time.time()),
        sha256=hashlib.sha256(original.encode(rows)).hexdigest(),
    )
    return data


def weekly(days):
    index = {}
    for r in days:
        t = r[0] // 1000
        o, h, l, c, v = map(float, r[1:6])
        if (
            r[0] != t * 1000
            or t % DAY
            or r[6] != (t + DAY) * 1000 - 1
            or t in index
            or not all(math.isfinite(x) for x in (o, h, l, c, v))
            or not 0 < l <= min(o, c) <= max(o, c) <= h
        ):
            raise ValueError("Invalid daily candle")
        if v > 0 and int(r[8]) > 0:
            index[t] = o, c, v
    out = {}
    for t in sorted(index):
        if t % WEEK == 0 and all(t + i * DAY in index for i in range(7)):
            out[t] = (
                index[t][0],
                index[t + 6 * DAY][1],
                sum(index[t + i * DAY][2] for i in range(7)),
            )
    return out


def public_tape(blob):
    for key, source in blob.items():
        expected = "USDTCHF" if key == "FX" else key + "USDT"
        if (
            source["pair"] != expected
            or source["sha256"]
            != hashlib.sha256(original.encode(source["rows"])).hexdigest()
        ):
            raise ValueError("Mismatched market or input digest")
    assets = [weekly(blob[k]["rows"]) for k in ASSETS]
    fx = original.index_rows(
        [r for r in blob["FX"]["rows"] if float(r[6]) > 0 and int(r[7]) > 0]
    )
    return assets, fx, (2, 2, 2)


def period(tape):
    legs, fx, _ = tape
    common = set.intersection(*(set(s) for s in (*legs, fx)))
    last = max(t for t in common if t + WEEK <= END)
    if END - (last + WEEK) > 30 * DAY:
        raise ValueError("No current common historical endpoint")
    first = last
    while first - WEEK in common:
        first -= WEEK
    first_eval = max(first + WINDOW * WEEK, math.ceil(original.START / WEEK) * WEEK)
    times = list(range(first_eval, last + WEEK, WEEK))
    if len(times) < 52:
        raise ValueError("Fewer than 52 common evaluation weeks")
    return times


def price(tape, t, col):
    legs, fx, route = tape
    return [s[t][col] * (fx[t][col] if n == 2 else 1) for s, n in zip(legs, route)]


def target(history, current, excluded, policy, objective_legs, *, extra_penalty=None,
           risk_adjustment=None):
    problem = allocation_problem(history, current)
    if policy == "passive":
        return [v if i != excluded else 0 for i, v in enumerate(LIMITS)]
    risk_delta = risk_adjustment(history, problem["weights_by_state"]) if risk_adjustment else None
    options = []
    for i, ok in enumerate(problem["feasible"]):
        if not ok or (excluded is not None and i & (1 << excluded)):
            continue
        w = problem["weights_by_state"][i]
        # Same objective and coefficient as the frozen optimizer, with the route's actual leg count.
        extra = sum(
            abs(wj - old) * ((1 + BASE_FRICTION) ** new - (1 + BASE_FRICTION) ** base)
            for wj, old, new, base in zip(w, current, objective_legs, LEGS)
        )
        if extra_penalty is not None:
            extra += extra_penalty(w, current, objective_legs)
        if risk_delta is not None:
            extra += risk_delta[i]
        options.append((problem["four_week_objective"][i] + extra, i))
    return problem["weights_by_state"][min(options)[1]]


def run_portfolio(tape, times, excluded, policy, friction, objective_legs=None, *,
                  extra_penalty=None, weekly_activity=None, risk_adjustment=None, decision_log=None,
                  target_schedule=None):
    legs, fx, route = tape
    if (policy == "scheduled") != (target_schedule is not None):
        raise ValueError("Scheduled controls require their own dated target schedule")
    if policy == "scheduled" and (excluded is not None or extra_penalty or risk_adjustment):
        raise ValueError("A scheduled control cannot also optimize its weights")
    objective_legs = objective_legs or route
    cash, qty = 10000.0, [0.0] * 3
    equity_path, flows = [cash], [0.0] * 3
    costs = 0.0
    turnover = 0.0
    n = 0
    largest_fx = 0.0
    annual = {}
    plans = {}

    def settle(orders, t, col):
        nonlocal n, cash, costs, largest_fx, turnover
        volume = 0.01 * fx[t - WEEK][2]
        remaining = volume
        chf = price(tape, t, col)
        for i in sorted(range(3), key=lambda j: orders[j] > 0):
            q = orders[i]
            sign = 1 if q > 0 else -1
            leg_factor = 1 + sign * friction
            native = legs[i][t][col]
            cap = 0.01 * legs[i][t - WEEK][2]
            if route[i] == 2:
                cap = min(cap, max(0, remaining) / (native * leg_factor))
            cap = min(
                cap, cash / (chf[i] * leg_factor ** route[i]) if sign == 1 else qty[i]
            )
            units = sign * math.floor(min(abs(q), cap) * 1e8 + 1e-7) / 1e8
            if not units:
                continue
            gross = units * chf[i]
            turnover += abs(gross)
            debit = gross * leg_factor ** route[i]
            costs += debit - gross
            flows[i] -= debit
            qty[i] = round(qty[i] + units, 8)
            cash -= debit
            n += 1
            if route[i] == 2:
                remaining -= abs(units) * native * leg_factor
        largest_fx = max(largest_fx, 100 * (volume - remaining) / (100 * volume))
        if remaining < -1e-6 or cash < -1e-6 or min(qty) < -1e-9:
            raise ValueError("Unfunded cash, units, or shared FX capacity")

    for step, t in enumerate(times):
        if t in plans:
            settle(plans.pop(t), t, 0)
        if step % 4 == 0 and (step == 0 or policy != "passive"):
            prev = price(tape, t - WEEK, 1)
            marked = cash + sum(q * p for q, p in zip(qty, prev))
            weights = [q * p / marked for q, p in zip(qty, prev)]
            if target_schedule is not None:
                w = target_schedule[t]
                if len(w) != len(LIMITS) or any(not 0 <= v <= cap for v, cap in zip(w, LIMITS)):
                    raise ValueError("Scheduled target outside the per-asset budgets")
            else:
                histories = dict(
                    zip(
                        ASSETS,
                        zip(*(price(tape, t - k * WEEK, 1) for k in range(WINDOW, 0, -1))),
                    )
                )
                w = target(histories, weights, excluded, policy, objective_legs,
                           extra_penalty=extra_penalty, risk_adjustment=risk_adjustment)
            if decision_log is not None:
                decision_log[t] = tuple(w)
            plans[t + WEEK] = original.orders(w, qty, marked, prev)
        if t == times[-1]:
            settle([-q for q in qty], t, 1)
        close = cash + sum(q * p for q, p in zip(qty, price(tape, t, 1)))
        if weekly_activity is not None:
            weekly_activity.append(dict(gross_exposure=(close - cash) / close,
                                        turnover_chf=turnover))
        year = datetime.fromtimestamp(t + WEEK - 1, timezone.utc).year
        annual.setdefault(year, [equity_path[-1], close])[1] = close
        equity_path.append(close)
    if max(qty) > 1e-7 or abs(sum(flows) - (cash - 10000)) > 0.01:
        raise ValueError("Unreconciled liquidation")
    peak = equity_path[0]
    dd = 0.0
    for eq in equity_path:
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    return dict(
        pnl_chf=round(cash - 10000, 2),
        attribution_chf={a: round(v, 2) for a, v in zip(ASSETS, flows)},
        max_close_drawdown_pct=round(100 * dd, 4),
        friction_chf=round(costs, 2),
        orders=n,
        annual_pnl_chf={k: round(p[1] - p[0], 2) for k, p in annual.items()},
        max_combined_previous_fx_volume_pct=round(largest_fx, 6),
    ), equity_path


def bootstrap(a, b, *, comparisons=1):
    delta = [
        math.log(x1 / x0) - math.log(y1 / y0)
        for x0, x1, y0, y1 in zip(a, a[1:], b, b[1:])
    ]
    n = len(delta)
    width = 13
    tail = n % width
    blocks = [sum(delta[(i + j) % n] for j in range(width)) for i in range(n)]
    partial = [sum(delta[(i + j) % n] for j in range(tail)) for i in range(n)]
    rng = random.Random(20261203)
    draws = []
    for _ in range(10000):
        total = sum(rng.choice(blocks) for _ in range(n // width))
        if tail:
            total += rng.choice(partial)
        draws.append(100 * math.expm1(52 * total / n))
    draws.sort()

    def percentile(q):
        idx = q * (len(draws) - 1)
        left = int(idx)
        return round(draws[left] + (idx - left) * (draws[left + 1] - draws[left]), 4)

    result = dict(
        paired_weeks=n,
        block_weeks=width,
        replications=len(draws),
        seed=20261203,
        annualized_relative_excess_pct=round(100 * math.expm1(52 * fmean(delta)), 4),
        percentile_95_pct=[percentile(0.025), percentile(0.975)],
    )
    if comparisons > 1:
        tail_probability = 0.025 / comparisons
        result["family_comparisons"] = comparisons
        result["percentile_family95_pct"] = [percentile(tail_probability), percentile(1 - tail_probability)]
    return result


def compare(tape, times, *, leave_out=True, literal=False):
    cases = {}
    for cut in [None, 0, 1, 2] if leave_out else [None]:
        scenario = {}
        for bps in (60, 100):
            spec, legs = run_portfolio(
                tape, times, cut, "exact", bps / 10000, LEGS if literal else None
            )
            passive, hold = run_portfolio(tape, times, cut, "passive", bps / 10000)
            scenario[str(bps)] = dict(
                exact=spec,
                passive=passive,
                cash_pnl_chf=0,
                paired_bootstrap=bootstrap(legs, hold),
            )
        cases["full" if cut is None else "without_" + ASSETS[cut]] = scenario
    return dict(
        first_decision=original.utc(times[0]),
        liquidation=original.utc(times[-1] + WEEK),
        weeks=len(times),
        cases=cases,
    )


def study(blob):
    source = json.loads(gzip.decompress(original.ARCHIVE.read_bytes()))
    series, _ = original.load_prices(source)
    reference = ([series[p] for p in original.PAIRS[:3]], series["USDCHF"], LEGS)
    other = public_tape(blob)
    full = period(reference)
    overlap = period(other)
    return dict(
        protocol_sha256=hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),
        input_sha256=hashlib.sha256(original.encode(blob)).hexdigest(),
        reference_sha256=hashlib.sha256(original.encode(source)).hexdigest(),
        coverage={
            k: dict(
                first_week=original.utc(min(s)),
                last_week=original.utc(max(s)),
                complete_weeks=len(s),
            )
            for k, s in zip((*ASSETS, "USDTCHF"), (*other[0], other[1]))
        },
        kraken=compare(reference, full),
        kraken_matched=compare(reference, overlap, leave_out=False),
        binance_kraken_fx=compare(other, overlap),
        literal_optimizer_on_binance=compare(
            other, overlap, leave_out=False, literal=True
        ),
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--capture", action="store_true")
    args = cli.parse_args()
    if args.capture:
        if ARCHIVE.exists():
            cli.error("Frozen tape already exists")
        ARCHIVE.write_bytes(gzip.compress(original.encode(capture()), mtime=0))
    result = study(json.loads(gzip.decompress(ARCHIVE.read_bytes())))
    REPORT.write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    for venue in (
        "kraken",
        "kraken_matched",
        "binance_kraken_fx",
        "literal_optimizer_on_binance",
    ):
        print(venue, result[venue]["first_decision"], result[venue]["weeks"])
        for case, s in result[venue]["cases"].items():
            r = s["60"]
            print(
                case,
                r["exact"]["pnl_chf"],
                r["passive"]["pnl_chf"],
                r["paired_bootstrap"]["percentile_95_pct"],
            )


if __name__ == "__main__":
    main()
