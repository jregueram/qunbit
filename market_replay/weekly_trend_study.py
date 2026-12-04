"""Frozen weekly portfolio replay. All orders and balances exist only in this process."""

import argparse
import gzip
import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from paper_trading.v2_market import FixedEndpoint
from strategies import weekly_trend


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/WEEKLY_TREND_INPUT_2026-11-30.json.gz"
REPORT = ROOT / "docs/WEEKLY_TREND_STUDY.json"
DAY = timedelta(days=1)
END = date(2026, 11, 30)
START = END - 364 * DAY
MID = START + 182 * DAY
PAIRS = {
    "BTC": "XXBTZUSD",
    "ETH": "XETHZUSD",
    "SOL": "SOLUSD",
    "XRP": "XXRPZUSD",
    "DOGE": "XDGUSD",
    "ADA": "ADAUSD",
}
FX = "USDCHF"
CASH = 10_000.0
DOCUMENTATION = "https://docs.kraken.com/api-reference/market-data/get-ohlc-data"


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def download_daily(pair, *, first_day, end_exclusive):
    """Fetch contiguous *closed* Kraken UTC candles for one fixed pair and date range."""
    if pair not in (*PAIRS.values(), FX):
        raise ValueError("Unexpected Kraken pair")
    url = "https://api.kraken.com/0/public/OHLC?" + urlencode({"pair": pair, "interval": 1440})
    req = Request(url, headers={"User-Agent": "Qunbit/weekly-public-research"})
    with build_opener(FixedEndpoint()).open(req, timeout=15) as response:
        raw = response.read(500001)
    if len(raw) > 500000:
        raise ValueError("Oversized venue response")
    known = time.time()
    envelope = json.loads(raw)
    if envelope["error"]:
        raise ValueError(f"{pair}: {envelope['error']}")
    rows = []
    for r in envelope["result"][pair][:-1]:
        begin = int(r[0])
        day = datetime.fromtimestamp(begin, timezone.utc).date()
        if not first_day <= day < end_exclusive:
            continue
        prices = [float(r[i]) for i in (1, 2, 3, 4)]
        o, h, low, c = prices
        volume = float(r[6])
        if (begin % 86400 or begin + 86400 > known
                or not all(math.isfinite(x) for x in (*prices, volume))
                or not 0 < low <= min(o, c) <= max(o, c) <= h
                or volume <= 0 or int(r[7]) <= 0
                or day != first_day + len(rows) * DAY):
            raise ValueError(f"{pair}: invalid or missing daily candle on {day}")
        rows.append(r)
    if len(rows) != (end_exclusive - first_day).days:
        raise ValueError(f"{pair}: venue history does not cover the requested window")
    return dict(pair=pair, url=url, received_at=utc(known), candles=rows,
                candles_sha256=digest(canonical(rows)))


def download():
    pairs = {**PAIRS, FX: FX}
    def fetch(item):
        symbol, pair = item
        return symbol, download_daily(pair, first_day=START - 181 * DAY, end_exclusive=END)

    with ThreadPoolExecutor(max_workers=3) as pool:
        markets = dict(pool.map(fetch, pairs.items()))
    return dict(provider="Kraken Spot REST", interval_minutes=1440,
                docs=DOCUMENTATION, first_day=str(START - 181 * DAY), end_exclusive=str(END),
                markets=markets)


def unpack(blob):
    indexed = {}
    for key, pair in {**PAIRS, FX: FX}.items():
        market = blob["markets"][key]
        rows = market["candles"]
        if market["pair"] != pair or digest(canonical(rows)) != market["candles_sha256"]:
            raise ValueError("Pair or digest mismatch")
        series = {}
        for r in rows:
            day = datetime.fromtimestamp(r[0], timezone.utc).date()
            if day in series:
                raise ValueError("Duplicate day")
            series[day] = dict(open=float(r[1]), close=float(r[4]), volume=float(r[6]))
        indexed[key] = series
    return indexed


def marks(data, day, field):
    fx = data[FX][day][field]
    return {k: data[k][day][field] * fx for k in PAIRS}


class Portfolio:
    def __init__(self, bp):
        self.rate = bp / 10000
        self.cash = self.peak = CASH
        self.units = dict.fromkeys(PAIRS, 0.0)
        self.max_dd = self.turnover = self.costs = 0.0
        self.max_asset_participation = self.max_fx_participation = 0.0
        self.legs = []

    def equity(self, mark):
        return self.cash + sum(self.units[k] * mark[k] for k in PAIRS)

    def mark(self, mark):
        equity = self.equity(mark)
        self.peak = max(self.peak, equity)
        self.max_dd = max(self.max_dd, 1 - equity / self.peak)

    def trade(self, changes, day, field, data, decision):
        prices = marks(data, day, field)
        buy_multiplier = (1 + self.rate) ** 2
        sell_multiplier = (1 - self.rate) ** 2
        # Settle sales first. If an opening gap exhausts cash, scale buys pro rata.
        sale_proceeds = sum(-min(0, q) * prices[k] * sell_multiplier for k, q in changes.items())
        buys = sum(max(0, q) * prices[k] * buy_multiplier for k, q in changes.items())
        scale = min(1.0, (self.cash + sale_proceeds) / buys) if buys else 1.0
        fx_usd_gross = 0.0
        for k, quantity in sorted(changes.items(), key=lambda item: (item[1] > 0, item[0])):
            q = quantity * scale if quantity > 0 else max(-self.units[k], quantity)
            if abs(q) < 1e-14:
                continue
            gross = q * prices[k]
            payment = gross * (buy_multiplier if q > 0 else sell_multiplier)
            drag = payment - gross
            self.cash -= payment
            self.units[k] += q
            self.turnover += abs(gross)
            self.costs += drag
            self.max_asset_participation = max(
                self.max_asset_participation, abs(q) / data[k][day - DAY]["volume"]
            )
            usd = q * data[k][day][field]
            fx_usd_gross += abs(usd) * (1 + self.rate if q > 0 else 1 - self.rate)
            self.legs.append(dict(market=k, observed_through=decision, execution_day=str(day),
                                  print=field, units=q, crypto_usd=data[k][day][field],
                                  usd_chf=data[FX][day][field], friction_chf=drag))
        self.max_fx_participation = max(
            self.max_fx_participation, fx_usd_gross / data[FX][day - DAY]["volume"]
        )
        if self.cash < -1e-7 or min(self.units.values()) < -1e-10:
            raise ValueError("Unfunded replay position")


def simulate(data, start, end, bp, policy):
    if start.weekday() != 0 or end.weekday() != 0 or start >= end:
        raise ValueError("Expected complete UTC weeks")
    wallet = Portfolio(bp)
    decisions = []
    due = None
    day = start
    while day < end:
        if day.weekday() == 0:
            known = day - DAY
            previous_marks = marks(data, known, "close")
            equity = wallet.equity(previous_marks)
            quantities, facts = {}, {}
            for k in PAIRS:
                current = wallet.units[k] * previous_marks[k] / equity
                if policy == "weekly":
                    closes = [
                        data[k][day - lag * DAY]["close"] * data[FX][day - lag * DAY]["close"]
                        for lag in range(181, 0, -1)
                    ]
                    wanted = weekly_trend.target(closes)
                    if wanted is None:
                        raise ValueError(f"Missing causal signal for {k} on {day}")
                    adjust = weekly_trend.rebalance(current, wanted)
                elif policy == "buy_hold" and day == start:
                    wanted, adjust = .10, True
                else:
                    continue
                facts[k] = dict(target=wanted, current=current, rebalance=adjust)
                if adjust:
                    quantities[k] = equity * wanted / previous_marks[k] - wallet.units[k]
            if facts:
                decisions.append(dict(review=str(day), last_bar_day=str(known),
                                      execution_open=str(day + DAY), directions=facts))
            due = quantities
        opening = marks(data, day, "open")
        wallet.mark(opening)
        if day.weekday() == 1 and due:
            wallet.trade(due, day, "open", data, str(day - 2 * DAY))
            wallet.mark(opening)
        closing = marks(data, day, "close")
        wallet.mark(closing)
        if day + DAY == end:
            wallet.trade({k: -q for k, q in wallet.units.items()}, day, "close", data,
                         "precommitted_final_liquidation")
            wallet.mark(closing)
        day += DAY
    if any(wallet.units.values()):
        raise ValueError("Incomplete final liquidation")
    return dict(pnl_chf=round(wallet.cash - CASH, 2), final_chf=round(wallet.cash, 2),
                max_drawdown_pct=round(100 * wallet.max_dd, 4),
                turnover_chf=round(wallet.turnover, 2), friction_chf=round(wallet.costs, 2),
                orders=len(wallet.legs), venue_legs=2 * len(wallet.legs),
                max_asset_pct_previous_day_volume=round(100 * wallet.max_asset_participation, 7),
                max_aggregate_fx_pct_previous_day_volume=round(100 * wallet.max_fx_participation, 7),
                decisions_sha256=digest(canonical(decisions)), fills_sha256=digest(canonical(wallet.legs)),
                decisions=decisions, fills=wallet.legs)


def study(blob):
    data = unpack(blob)
    periods = {}
    for label, start, end in (("year", START, END), ("first_half", START, MID),
                              ("second_half", MID, END)):
        scenarios = {}
        for bp in (20, 60, 100):
            runs = {}
            for policy in ("cash", "buy_hold", "weekly"):
                result = simulate(data, start, end, bp, policy)
                # The default chronology is archived in full. Stress paths reproduce from the inputs.
                if bp != 20:
                    result.pop("fills")
                    result.pop("decisions")
                runs[policy] = result
            scenarios[str(bp)] = runs
        periods[label] = dict(first_day=str(start), end_exclusive=str(end), scenarios=scenarios)
    def metric(period, bp, strategy, field):
        return periods[period]["scenarios"][str(bp)][strategy][field]
    tests = {
        f"both_halves_positive_{bp}bp": all(
            metric(p, bp, "weekly", "pnl_chf") > 0 for p in ("first_half", "second_half")
        ) for bp in (20, 60)
    }
    tests["year_positive_60bp"] = metric("year", 60, "weekly", "pnl_chf") > 0
    tests["year_drawdown_below_buy_hold"] = all(
        metric("year", bp, "weekly", "max_drawdown_pct") < metric("year", bp, "buy_hold", "max_drawdown_pct")
        for bp in (20, 60)
    )
    return dict(input_sha256=digest(canonical(blob)),
                strategy_sha256=digest(Path(weekly_trend.__file__).read_bytes()),
                study_sha256=digest(Path(__file__).read_bytes()), initial_chf=CASH,
                input_archive=ARCHIVE.name, costs_per_leg_bp=[20, 60, 100],
                observed_at={k: v["received_at"] for k, v in blob["markets"].items()},
                order_latency_hours=24, promotion_checks=tests, passes=all(tests.values()), periods=periods)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--collect", action="store_true", help="Collect and freeze public daily candles")
    args = cli.parse_args()
    if args.collect:
        if ARCHIVE.exists():
            cli.error("A frozen archive already exists; omit --collect to replay it.")
        data = download()
        ARCHIVE.write_bytes(gzip.compress(canonical(data), mtime=0))
    data = json.loads(gzip.decompress(ARCHIVE.read_bytes()))
    report = study(data)
    REPORT.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    for name, period in report["periods"].items():
        print(name, [(bp, {k: (v["pnl_chf"], v["max_drawdown_pct"]) for k,v in run.items()})
                     for bp, run in period["scenarios"].items()])
    print(report["promotion_checks"])


if __name__ == "__main__":
    main()
