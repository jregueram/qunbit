"""Replay a preregistered three-asset USD study on issuer NAVs, without account access."""

import argparse
import hashlib
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from itertools import pairwise
from math import fsum, isfinite, log
from pathlib import Path
from statistics import fmean, variance

from agents.quantum_allocation import solve


ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "etf_trend"
PROTOCOL = ROOT / "docs" / "ETF_TREND_PROTOCOL.md"
OUTPUT = ROOT / "docs" / "ETF_TREND_STUDY.json"
NS = "{urn:schemas-microsoft-com:office:spreadsheet}"
URL = ("https://www.blackrock.com/varnish-api/uk-retail01-product-data/product-data/api/v1/"
       "get-fund-document?appSubType=ISHARES&appType=PRODUCT_PAGE&component=fundDownloadV2"
       "&locale=en_GB&portfolioId={}&targetSite=ishares-uk&userType=individual")
INSTRUMENTS = (("253743", "IE00B5BMR087", "Accumulating"),
               ("253745", "IE00B3VWN518", "Accumulating"),
               ("258441", "IE00B4ND3602", "No Income"))
START, SPLIT, END = date(2013, 1, 1), date(2021, 1, 1), date(2026, 11, 30)
ANCHOR = date(2013, 1, 4)
DAY = timedelta(days=1)
WEEK = 7 * DAY
CRISES = {"2018-Q4": (date(2018, 10, 1), date(2019, 1, 1)),
          "COVID": (date(2020, 2, 19), date(2020, 3, 24)),
          "2022": (date(2022, 1, 1), date(2023, 1, 1))}


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def table(sheet):
    return [[c.text for c in row.findall(".//" + NS + "Data")]
            for row in sheet.findall(".//" + NS + "Row")]


def parse_issuer(raw, instrument):
    product, isin, income = instrument
    # Issuer uses literal '&' in equity fund names in its SpreadsheetML.
    xml = re.sub(rb"&(?!amp;|lt;|gt;|quot;|apos;|#(?:\d+|x[\dA-Fa-f]+);)", b"&amp;", raw)
    sheets = {w.get(NS + "Name"): w for w in ET.fromstring(xml).findall(NS + "Worksheet")}
    facts = dict(r for r in table(sheets["Key Facts"]) if len(r) == 2)
    if (facts["ISIN"], facts["Base Currency"], facts["Use of Income"]) != (isin, "USD", income):
        raise ValueError(f"Unexpected share class, currency or income policy for {isin}")
    nav = {}
    for row in table(sheets["Historical NAVs"]):
        if len(row) != 2:
            continue
        day = datetime.strptime(row[0].replace("Sept", "Sep"), "%d/%b/%Y").date()
        price = float(row[1].replace(",", ""))
        if not isfinite(price) or price <= 0 or day in nav:
            raise ValueError(f"Non-positive or duplicate NAV: {isin} {day}")
        if day < END:
            nav[day] = price
    growth = {}
    for row in table(sheets["Growth of Hypothetical 10,000"])[1:]:
        if len(row) > 1 and row[1] not in (None, "-", ""):
            day = datetime.strptime(row[0].replace("Sept", "Sep"), "%a, %d %b %Y").date()
            growth[day] = float(row[1].replace(",", ""))
    anomalies = []
    matched = sorted(nav.keys() & growth.keys())
    for a, b in pairwise(matched):
        change_difference = (nav[b] / nav[a]) / (growth[b] / growth[a]) - 1
        if b >= START - 40 * WEEK and abs(change_difference) > .005:
            anomalies.append(dict(start=str(a), end=str(b),
                                  return_difference_bps=round(change_difference * 10000, 3)))
    content = "\n".join(f"{d},{nav[d]:.2f}" for d in sorted(nav)).encode("ascii")
    meta = dict(product=product, isin=isin, currency="USD", income=income, url=URL.format(product),
                source_sha256=digest(raw), nav_sha256=digest(content), nav_rows=len(nav),
                first=str(min(nav)), last=str(max(nav)), compared_total_return_dates=len(matched),
                discrepancies_over_50bps=anomalies)
    return nav, meta


def load_inputs(cache):
    series, sources = [], []
    cache.mkdir(parents=True, exist_ok=True)
    for instrument in INSTRUMENTS:
        product = instrument[0]
        path = cache / f"{product}.xml"
        if not path.exists():
            req = urllib.request.Request(URL.format(product), headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as response:
                data = response.read()
            parse_issuer(data, instrument)
            path.write_bytes(data)
        daily, source = parse_issuer(path.read_bytes(), instrument)
        source["captured_utc"] = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        series.append(daily)
        sources.append(source)
    common = sorted(set.intersection(*(set(s) for s in series)))
    for source in sources:
        for item in source["discrepancies_over_50bps"]:
            item["start_common"] = date.fromisoformat(item["start"]) in common
            item["end_common"] = date.fromisoformat(item["end"]) in common
    return {d: tuple(s[d] for s in series) for d in common}, sources


def problem(weeks, current):
    """Same economic objective as the CHF strategic solver, with USD legs and 1/3 budgets."""
    eligible = [s[-1] > fmean(s) for s in zip(*weeks)]
    returns = [tuple(log(y / x) for x, y in zip(a, b)) for a, b in pairwise(weeks)]
    vectors = [tuple(1 / 3 if mask & (1 << bit) else 0 for bit in range(3)) for mask in range(8)]
    feasible = [all(not w or allowed for w, allowed in zip(ws, eligible)) for ws in vectors]
    raw = []
    for weights in vectors:
        mix = [fsum(w * r for w, r in zip(weights, row)) for row in returns]
        turn = .006 * fsum(abs(old - new) for old, new in zip(current, weights))
        raw.append(-4 * fmean(mix) + 6 * variance(mix) + turn)
    lo, hi = min(raw), max(raw)
    energies = [(value - lo) / max(hi - lo, 1e-8) + (0 if ok else 1.25)
                for value, ok in zip(raw, feasible)]
    exact = min(range(8), key=energies.__getitem__)
    return energies, exact, vectors[exact], tuple(1 / 3 if x else 0 for x in eligible)


@dataclass
class Wallet:
    cash: float = 10_000.0
    units: list = field(default_factory=lambda: [0.0] * 3)
    fees: float = 0.0
    orders: int = 0

    def value(self, prices):
        return self.cash + fsum(u * p for u, p in zip(self.units, prices))

    def execute(self, changes, prices, cost):
        for sign in (-1, 1):
            requested = [q if q * sign > 1e-12 else 0.0 for q in changes]
            scale = 1.0
            if sign == 1:
                required = fsum(q * p * (1 + cost) for q, p in zip(requested, prices))
                if required > 0:
                    scale = min(1.0, max(0.0, self.cash) / required)
            for i, qty in enumerate(requested):
                q = qty * scale if qty >= 0 else -min(-qty, self.units[i])
                if abs(q) < 1e-12:
                    continue
                notional = q * prices[i]
                fee = abs(notional) * cost
                self.cash -= notional + fee
                self.units[i] += q
                self.fees += fee
                self.orders += 1
        assert self.cash > -1e-7 and min(self.units) >= -1e-10


def schedule(marks, start, end):
    days = sorted(marks)
    weekly = {}
    for day in days:
        if day.weekday() < 5:
            weekly[day + (4 - day.weekday()) * DAY] = day
    events = {}
    planned = max(0, (start - ANCHOR).days // 28)
    signal = ANCHOR + planned * 28 * DAY
    while signal < end:
        if signal >= start:
            window = [weekly.get(signal - k * WEEK) for k in reversed(range(40))]
            due = signal + WEEK
            ix = bisect_left(days, due)
            if all(window) and ix < len(days) and days[ix] <= due + 4 * DAY and days[ix] < end:
                events[signal] = (days[ix], window)
        signal += 28 * DAY
    return events


def simulate(marks, start, end, rate, style):
    events = schedule(marks, start, end)
    marked = sorted(d for d in marks if start <= d < end)
    if len(marked) < 2:
        raise ValueError("Insufficient primary series in requested period")
    wallet = Wallet()
    ledger, curve, pending = [], {}, {}
    audit = []
    for day in sorted(set(marked) | set(events)):
        if day in events:
            fill, window = events[day]
            if style != "cash" and (style != "passive" or not ledger):
                signal_mark = marks[window[-1]]
                equity = wallet.value(signal_mark)
                current = tuple(q * p / equity for q, p in zip(wallet.units, signal_mark))
                history = [marks[d] for d in window]
                energy, exact, weights, simple = problem(history, current)
                target = {"exact": weights, "trend": simple, "passive": (1 / 3,) * 3}[style]
                changes = [w * equity / p - qty for w, p, qty in zip(target, signal_mark, wallet.units)]
                pending[fill] = changes
                ledger.append((day, fill))
                if style == "exact":
                    _, probabilities, gamma, beta = solve(tuple(energy))
                    mode = max(range(8), key=lambda k: (round(probabilities[k], 12), -k))
                    audit.append(dict(decision=str(day), latest_nav=str(window[-1]), execution=str(fill),
                                      exact=exact, cpu_mode=mode, p_exact=probabilities[exact],
                                      mode_energy_gap=energy[mode] - energy[exact],
                                      gamma=gamma, beta=beta, energies=energy))
        if day not in marks:
            continue
        if day in pending:
            wallet.execute(pending.pop(day), marks[day], rate)
        if day == marked[-1]:
            wallet.execute([-q for q in wallet.units], marks[day], rate)
        curve[day] = wallet.value(marks[day])
    peak, dd = 10000.0, 0.0
    for value in curve.values():
        peak = max(peak, value)
        dd = max(dd, 1 - value / peak)
    episodes = {}
    for label, (a, b) in CRISES.items():
        if a < start or b > end:
            continue
        # Draw from the last valuation before the episode; for COVID, start on the named close.
        eligible = [d for d in curve if (d <= a if label == "COVID" else d < a)]
        stop = max(d for d in curve if d < b)
        anchor = max(eligible)
        episodes[label] = dict(start=str(anchor), end=str(stop),
                               return_pct=round(100 * (curve[stop] / curve[anchor] - 1), 4))
    return dict(first_mark=str(marked[0]), last_mark=str(marked[-1]), daily_marks=len(marked),
                net_usd=round(wallet.cash - 10000, 2), max_daily_drawdown_pct=round(dd * 100, 4),
                fees_usd=round(wallet.fees, 2), legs=wallet.orders, decisions=len(ledger),
                episodes=episodes), audit


def run(cache):
    marks, sources = load_inputs(cache)
    results, circuit = {}, {}
    for name, a, b in (("continuous", START, END), ("early", START, SPLIT), ("reserved", SPLIT, END)):
        results[name], circuit[name] = {}, {}
        for bps in (60, 100):
            branches = {}
            for style in ("cash", "passive", "trend", "exact"):
                branches[style], audit = simulate(marks, a, b, bps / 10000, style)
                if audit:
                    circuit[name][str(bps)] = {
                        "n": len(audit), "same": sum(r["cpu_mode"] == r["exact"] for r in audit),
                        "mean_probability_exact": fmean(r["p_exact"] for r in audit),
                        "mean_normalized_modal_regret": fmean(r["mode_energy_gap"] for r in audit),
                        "receipts": audit,
                    }
            results[name][str(bps)] = branches
    passed = all(s["exact"]["net_usd"] > max(0, s["passive"]["net_usd"])
                 and s["exact"]["max_daily_drawdown_pct"] < s["passive"]["max_daily_drawdown_pct"]
                 for s in results["reserved"].values())
    return dict(protocol_sha256=digest(PROTOCOL.read_bytes()), denomination="USD",
                public_issuer_sources=sources, results=results, ideal_cpu_diagnostic=circuit,
                hardware_jobs=0, gate_passed=passed)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--cache", type=Path, default=CACHE)
    cli.add_argument("--output", type=Path, default=OUTPUT)
    cli.add_argument("--verify", action="store_true", help="Compare the fixed inputs and replay to the saved report")
    args = cli.parse_args()
    result = run(args.cache)
    if args.verify:
        expected = json.loads(args.output.read_text(encoding="utf-8"))
        for key in ("protocol_sha256", "results", "ideal_cpu_diagnostic", "gate_passed"):
            if expected[key] != result[key]:
                raise SystemExit(f"Historical replay differs on {key}")
        if [s["nav_sha256"] for s in expected["public_issuer_sources"]] != [
            s["nav_sha256"] for s in result["public_issuer_sources"]
        ]:
            raise SystemExit("Issuer NAV series changed through the fixed cutoff")
    else:
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    for name, cohort in result["results"].items():
        for bps, strategies in cohort.items():
            print(name, bps, [(k, v["net_usd"], v["max_daily_drawdown_pct"]) for k, v in strategies.items()])
