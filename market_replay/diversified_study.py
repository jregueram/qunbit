"""Causal multi-year CHF comparison on four Kraken weekly series, with frozen inputs."""

import argparse
import gzip
import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from strategies.diversified import ASSETS, BASE_FRICTION, LEGS, LIMITS, WEEK, WINDOW, allocation_problem

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/DIVERSIFIED_INPUT_2026-11-30.json.gz"
REPORT = ROOT / "docs/DIVERSIFIED_STUDY.json"
PAIRS = ("XBTCHF", "ETHCHF", "PAXGUSD", "USDCHF")
START = datetime(2021, 1, 1, tzinfo=UTC).timestamp()
END = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
CAPITAL = 10_000.0
FEE_RATE = .004


def utc(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fetch_pair(pair, *, end=None):
    if pair not in PAIRS:
        raise ValueError("Unknown series")
    url = "https://api.kraken.com/0/public/OHLC?" + urlencode(dict(pair=pair, interval=10080))
    with urlopen(Request(url, headers={"User-Agent": "Qunbit/weekly-chf-study"}), timeout=12) as res:
        data = res.read(500001)
    if len(data) > 500000:
        raise ValueError("Oversized venue reply")
    body = json.loads(data)
    if body["error"]:
        raise ValueError(f"{pair} error from venue")
    at = time.time()
    cutoff = min(at, end) if end else at
    # The last OHLC record is always the still-open Kraken interval.
    raw = [r for r in body["result"][pair][:-1] if r[0] + WEEK <= cutoff]
    index_rows(raw)
    return dict(pair=pair, url=url, received_at=utc(at), candles=raw,
                digest=hashlib.sha256(encode(raw)).hexdigest())


def index_rows(rows):
    indexed = {}
    for row in rows:
        t = row[0]
        o, high, low, c, volume = (float(row[i]) for i in (1, 2, 3, 4, 6))
        if (type(t) is not int or t % WEEK or t in indexed or
                not all(math.isfinite(x) for x in (o, high, low, c, volume)) or
                not 0 < low <= min(o, c) <= max(o, c) <= high or volume <= 0 or int(row[7]) <= 0):
            raise ValueError("Invalid or untraded weekly candle")
        indexed[t] = (o, c, volume)
    return indexed


def load_prices(blob):
    series = {}
    for p in PAIRS:
        data = blob[p]
        if data["pair"] != p or hashlib.sha256(encode(data["candles"])).hexdigest() != data["digest"]:
            raise ValueError("Weekly price identity or digest mismatch")
        series[p] = index_rows(data["candles"])
    times = sorted(set.intersection(*(set(s) for s in series.values())))
    if not times or any(b - a != WEEK for a, b in zip(times, times[1:])):
        raise ValueError("Missing common weekly price")
    return series, times


def observed(series, t, f):
    return [series[PAIRS[0]][t][f], series[PAIRS[1]][t][f],
            series["PAXGUSD"][t][f] * series["USDCHF"][t][f]]


def mark(cash, qty, prices):
    return cash + math.fsum(q * p for q, p in zip(qty, prices, strict=True))


def orders(wanted, actual, eq, price):
    return [(target * eq / p - qty) if (target == 0 and qty > 0) or abs(qty * p / eq - target) >= .02 else 0.0
            for target, qty, p in zip(wanted, actual, price, strict=True)]


def simulate(series, times, policy, friction):
    start_i = next(i for i, t in enumerate(times) if t >= START and i >= WINDOW)
    qty = [0.0] * 3
    cash = peak = CAPITAL
    dd, turnover = 0.0, 0.0
    close_peak, close_drawdown = CAPITAL, 0.0
    flows = [0.0] * 3
    decisions, receipts, years = [], [], {}
    due = None
    finished = CAPITAL

    def execute(changes, t, field, decision):
        nonlocal cash, turnover
        prices = observed(series, t, field)
        for j in sorted(range(3), key=lambda j: changes[j] > 0):
            p, q = prices[j], changes[j]
            prev = t - WEEK
            cap = .01 * series[PAIRS[j]][prev][2]
            if j == 2:
                # The crypto leg's costs change the USD actually exchanged on the FX leg.
                usd_per_unit = series["PAXGUSD"][t][field] * (1 + friction if q > 0 else 1 - friction)
                cap = min(cap, .01 * series["USDCHF"][prev][2] / usd_per_unit)
            signed = min(q, cap) if q > 0 else -min(-q, cap, qty[j])
            mult = (1 + friction if signed > 0 else 1 - friction) ** LEGS[j]
            if signed > 0:
                signed = min(signed, cash / (p * mult))
            signed = math.copysign(math.floor(abs(signed) * 1e8 + 1e-7) / 1e8, signed)
            if not signed:
                continue
            gross = signed * p
            settled = gross * mult
            costs = settled - gross
            fees = costs * FEE_RATE / friction
            turnover += abs(gross)
            qty[j] = round(qty[j] + signed, 8)
            flows[j] -= settled
            cash -= settled
            receipts.append(dict(asset=ASSETS[j], decision_at=utc(decision), priced_at=utc(t if field == 0 else t + WEEK),
                                 field="open" if field == 0 else "close", units=signed, price_chf=p,
                                 friction_chf=costs, modeled_fee_chf=fees,
                                 modeled_spread_slippage_chf=costs-fees, execution_legs=LEGS[j],
                                 previous_crypto_volume_pct=100*abs(signed)/series[PAIRS[j]][prev][2],
                                 previous_fx_volume_pct=100*abs(signed)*usd_per_unit/series["USDCHF"][prev][2]
                                 if j == 2 else None))
        if cash < -1e-6 or min(qty) < -1e-7:
            raise ValueError("Unfunded execution")

    for i in range(start_i, len(times)):
        t = times[i]
        open_px = observed(series, t, 0)
        if due is not None:
            decision, changes = due
            execute(changes, t, 0, decision)
            due = None
        if (i - start_i) % 4 == 0:
            previous = times[i - 1]
            last = observed(series, previous, 1)
            eq = mark(cash, qty, last)
            history = dict(zip(ASSETS, map(list, zip(*(observed(series, s, 1) for s in times[i-WINDOW:i]), strict=True)), strict=True))
            problem = allocation_problem(history, [q*p/eq for q,p in zip(qty, last, strict=True)])
            if policy == "passive":
                targets = LIMITS if i == start_i else None
            elif policy == "trend":
                targets = problem["targets"]
            elif policy == "classical_exact":
                targets = problem["exact_weights"]
            else:
                raise ValueError("Unknown policy")
            if targets is not None:
                changes = orders(targets, qty, eq, last)
                due = (t, changes)
                decisions.append(dict(known_through=utc(previous+WEEK), decision_at=utc(t), intended_open=utc(t+WEEK),
                                      weights=list(targets), exact_state=problem["exact_state"]))
        op = mark(cash, qty, open_px)
        peak = max(peak, op)
        dd = max(dd, 1 - op / peak)
        finish = t + WEEK
        if i == len(times) - 1:
            execute([-q for q in qty], t, 1, t)
            if max(qty) > 1e-7:
                raise ValueError("Terminal liquidation lacked capacity")
        finished = mark(cash, qty, observed(series, t, 1))
        peak = max(peak, finished)
        dd = max(dd, 1 - finished / peak)
        close_peak = max(close_peak, finished)
        close_drawdown = max(close_drawdown, 1 - finished / close_peak)
        year = datetime.fromtimestamp(finish-1, UTC).year
        annual = years.setdefault(year, {"opening_chf": CAPITAL if not years else last_end, "closing_chf": finished})
        annual["closing_chf"] = finished
        last_end = finished
    pnl = finished - CAPITAL
    if abs(math.fsum(flows) - pnl) > .01:
        raise ValueError("Unreconciled asset flows")
    return dict(policy=policy, equity_chf=finished, net_chf=pnl, max_observed_drawdown_pct=dd*100,
                max_close_drawdown_pct=close_drawdown*100, max_open_and_close_drawdown_pct=dd*100,
                orders=len(receipts), turnover_chf=turnover, modeled_friction_chf=math.fsum(r["friction_chf"] for r in receipts),
                modeled_fee_chf=math.fsum(r["modeled_fee_chf"] for r in receipts),
                modeled_spread_slippage_chf=math.fsum(r["modeled_spread_slippage_chf"] for r in receipts),
                net_chf_by_asset=dict(zip(ASSETS, flows, strict=True)), annual=years, decisions=decisions, receipts=receipts)


def run(blob):
    series, times = load_prices(blob)
    times = [t for t in times if t + WEEK <= END]
    start = next(t for i, t in enumerate(times) if i >= WINDOW and t >= START)
    return dict(model="chf-diversified-40w-v1", first_decision=utc(start), liquidation=utc(times[-1]+WEEK),
                initial_chf=CAPITAL, cash_net_chf=0, sha256_input=hashlib.sha256(encode(blob)).hexdigest(),
                fee_bp_per_side_per_leg=round(FEE_RATE*10000), protocol_sha256=hashlib.sha256(
                    (ROOT / "docs/DIVERSIFIED_PROTOCOL.md").read_bytes()).hexdigest(),
                evaluated_weeks=sum(t >= start for t in times), source_type="observed OHLC, modeled trades",
                scenarios={str(round(rate * 10000)):{p:simulate(series,times,p,rate)
                         for p in ("trend","classical_exact","passive")} for rate in (BASE_FRICTION,.01)})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture", action="store_true")
    args = parser.parse_args()
    if args.capture:
        if ARCHIVE.exists():
            raise SystemExit("Frozen input already exists")
        with ThreadPoolExecutor(4) as pool:
            blob = dict(zip(PAIRS, pool.map(lambda p: fetch_pair(p, end=END), PAIRS), strict=True))
        ARCHIVE.write_bytes(gzip.compress(encode(blob), mtime=0))
    blob = json.loads(gzip.decompress(ARCHIVE.read_bytes()))
    result = run(blob)
    REPORT.write_text(json.dumps(result, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    print(result["first_decision"], result["liquidation"], result["evaluated_weeks"])
    for rate, variants in result["scenarios"].items():
        for p, r in variants.items():
            print(rate, p, round(r["net_chf"],2), round(r["max_observed_drawdown_pct"],2), r["orders"],
                  {y:round(b["closing_chf"]-b["opening_chf"],2) for y,b in r["annual"].items()})


if __name__ == "__main__":
    main()
