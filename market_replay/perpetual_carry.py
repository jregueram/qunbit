"""Dated cash/futures basis and settled funding replay. No account or order connections."""

import argparse
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
import time
from urllib.parse import urlencode

from market_replay import diversified_robustness as sources
from market_replay import diversified_study as original


ROOT = original.ROOT
ARCHIVE = ROOT / "docs/PERPETUAL_CARRY_INPUT_2026-11-30.json.gz"
REPORT = ROOT / "docs/PERPETUAL_CARRY_STUDY.json"
PROTOCOL = ROOT / "docs/PERPETUAL_CARRY_PROTOCOL.md"
SPOT_ARCHIVE = sources.ARCHIVE
ASSETS = ("BTC", "ETH")
DAY, WEEK, SLOT, HOLD = 86400, 7 * 86400, 8 * 3600, 28 * 86400
FIRST = int(datetime(2021, 1, 7, tzinfo=timezone.utc).timestamp())
END = int(original.END)


def digest(obj):
    return hashlib.sha256(original.encode(obj)).hexdigest()


def capture_one(item):
    asset, stream = item
    symbol = asset + "USDT"
    begin = (FIRST - 30 * DAY) * 1000
    until = (END + DAY) * 1000
    rows, urls = [], []
    while begin < until:
        end = min(begin + 170 * DAY * 1000 - 1, until - 1)
        params = dict(symbol=symbol, startTime=begin, endTime=end, limit=1000)
        if stream != "fundingRate":
            params["interval"] = "1d"
        url = f"https://fapi.binance.com/fapi/v1/{stream}?" + urlencode(params)
        page = sources.fetch(url)
        if not isinstance(page, list) or len(page) >= 1000:
            raise ValueError(f"{symbol} incomplete {stream} page")
        urls.append(url)
        rows.extend(page)
        begin = end + 1
    return asset + "_" + stream, dict(
        symbol=symbol,
        field=stream,
        urls=urls,
        rows=rows,
        captured_at=original.utc(time.time()),
        sha256=digest(rows),
    )


def capture():
    with ThreadPoolExecutor(3) as pool:
        return dict(
            pool.map(
                capture_one,
                [
                    (a, s)
                    for a in ASSETS
                    for s in ("klines", "markPriceKlines", "fundingRate")
                ],
            )
        )


def bars(rows, *, mark=False):
    out = {}
    for r in rows:
        t = r[0] // 1000
        o, h, l, c, v = map(float, r[1:6])
        if (
            t % DAY
            or r[0] != t * 1000
            or r[6] != (t + DAY) * 1000 - 1
            or t in out
            or not all(math.isfinite(x) for x in (o, h, l, c, v))
            or not 0 < l <= min(o, c) <= max(o, c) <= h
        ):
            raise ValueError("Invalid daily market observation")
        if mark or (v > 0 and int(r[8]) > 0):
            out[t] = dict(open=o, high=h, low=l, close=c, volume=v)
    return out


def tape(blob):
    spot_blob = json.loads(gzip.decompress(SPOT_ARCHIVE.read_bytes()))
    kraken = json.loads(gzip.decompress(original.ARCHIVE.read_bytes()))
    fx = {}
    for name, obj, rows_field, checksum_field in (
        ("USDT", spot_blob["FX"], "rows", "sha256"),
        ("USD", kraken["USDCHF"], "candles", "digest"),
    ):
        if (
            obj["pair"] != name + "CHF"
            or digest(obj[rows_field]) != obj[checksum_field]
        ):
            raise ValueError("Unexpected CHF history")
        fx[name] = original.index_rows(obj[rows_field])
    out = {}
    for a in ASSETS:
        native = spot_blob[a]
        if native["pair"] != a + "USDT" or digest(native["rows"]) != native["sha256"]:
            raise ValueError("Unexpected Binance spot history")
        rows = {}
        for field in ("klines", "markPriceKlines", "fundingRate"):
            src = blob[a + "_" + field]
            if (
                src["symbol"] != a + "USDT"
                or src["field"] != field
                or digest(src["rows"]) != src["sha256"]
            ):
                raise ValueError("Unexpected Binance futures history")
            rows[field] = src["rows"]
        events = {}
        for e in rows["fundingRate"]:
            if e["symbol"] != a + "USDT":
                raise ValueError("Unexpected settlement symbol")
            t = e["fundingTime"] / 1000
            slot = round(t / SLOT) * SLOT
            if abs(t - slot) > 60 or slot in events:
                raise ValueError("Irregular or duplicate settlement")
            rate = float(e["fundingRate"])
            price = float(e.get("markPrice") or 0)
            if not math.isfinite(rate) or not math.isfinite(price) or price < 0:
                raise ValueError("Invalid funding observation")
            events[slot] = dict(
                time=t, rate=rate, mark=price, usd_per_unit=rate * price
            )
        out[a] = dict(
            spot=bars(native["rows"]),
            futures=bars(rows["klines"]),
            marks=bars(rows["markPriceKlines"], mark=True),
            events=events,
        )
    return out, fx


def intervals(data, fx):
    starts = list(range(FIRST, END - HOLD + 1, HOLD))
    missing = {}
    for t in starts:
        flags = set()
        for cur, rows in fx.items():
            if any(k not in rows for k in (t - WEEK, t, t + HOLD)):
                flags.add(cur + "CHF")
        for a, s in data.items():
            if any(
                d not in s[m]
                for m in ("spot", "futures", "marks")
                for d in range(t - 2 * DAY, t + HOLD + 1, DAY)
            ):
                flags.add(a + "_daily_bars")
            for slot in range(t - HOLD, t + HOLD + 1, SLOT):
                e = s["events"].get(slot)
                if e is None:
                    flags.add(a + "_settlement")
                elif not e["mark"]:
                    flags.add(a + "_settlement_mark")
        if flags:
            missing[t] = sorted(flags)
    last_missing = max(missing, default=FIRST - HOLD)
    good = [t for t in starts if t > last_missing]
    return good, dict(
        scheduled=len(starts),
        complete=len(good),
        reasons=dict(Counter(k for flags in missing.values() for k in flags)),
        excluded=[
            dict(start=original.utc(t), reasons=flags) for t, flags in missing.items()
        ],
    )


def known_interest(series, t):
    # The event stamped at this opening has not yet been received for the decision.
    return sum(series["events"][d]["usd_per_unit"] for d in range(t - HOLD, t, SLOT))


def hurdle(series, t, spot_cost, futures_cost, fx_cost):
    s = series["spot"][t - 2 * DAY]["close"]
    f = series["futures"][t - 2 * DAY]["close"]
    opening = s * (1 + spot_cost) + f * (1 + futures_cost)
    flat_exit = s * (1 - spot_cost) + f * (1 - futures_cost)
    return opening * (1 + fx_cost) / (1 - fx_cost) - flat_exit


def episode(series, t, capital, size_usdt, fx, fee, already_traded_units=0):
    sc, fc, xc = fee
    end = t + HOLD
    s0 = series["spot"][t]["open"]
    f0 = series["futures"][t]["open"]
    x0, x1 = fx[t][0], fx[end][0]
    per_unit = s0 * (1 + sc) + f0 * (1 + fc)
    tradeable = min(
        capital / (x0 * (1 + xc) * per_unit),
        size_usdt / per_unit,
        max(0, 0.01 * series["spot"][t - DAY]["volume"] - already_traded_units),
        max(0, 0.01 * series["futures"][t - DAY]["volume"] - already_traded_units),
    )
    qty = math.floor(tradeable * 1e8) / 1e8
    if qty <= 0:
        return None
    s1 = series["spot"][end]["open"]
    f1 = series["futures"][end]["open"]
    funding = 0.0
    forced = None
    stress = False
    min_margin = math.inf
    min_stressed = math.inf
    count = 0
    for day in range(t, end, DAY):
        # Enter just after the boundary settlement, exit after the final boundary settlement.
        due = [
            series["events"][slot]["usd_per_unit"]
            for slot in range(day + SLOT, day + DAY + 1, SLOT)
        ]
        peak = series["marks"][day]["high"]
        debits = sum(min(0, payment) for payment in due)
        support = f0 + funding + debits

        def net_margin(mark):
            return (support + f0 - mark) / mark - fc

        low = net_margin(peak)
        shock = net_margin(1.3 * peak)
        min_margin = min(min_margin, low)
        min_stressed = min(min_stressed, shock)
        stress |= shock <= 0.05
        if low <= 0.05:
            forced = day
            s1 = series["spot"][day]["low"]
            f1 = max(peak, series["futures"][day]["high"])
            funding += debits
            count += sum(x < 0 for x in due)
            break
        funding += sum(due)
        count += len(due)
    used = qty * per_unit
    basis = qty * ((s1 - s0) + (f0 - f1))
    paid = qty * funding
    trading = qty * ((s1 + s0) * sc + (f1 + f0) * fc)
    final_usdt = used + basis + paid - trading
    if final_usdt < 0:
        raise ArithmeticError(
            "Isolated collateral and spot exhausted under modeled liquidation; path unresolved"
        )
    sold_at = end if forced is None else forced
    if qty > 0.01 * min(
        series[k][sold_at - DAY]["volume"] for k in ("spot", "futures")
    ):
        raise ArithmeticError("Terminal exit exceeds prior day's market volume")
    fx_drag = xc * (used * x0 + final_usdt * x1)
    currency = used * (x1 - x0)
    pnl = final_usdt * x1 * (1 - xc) - used * x0 * (1 + xc)
    if (
        abs(pnl - (basis * x1 + paid * x1 - trading * x1 + currency - fx_drag))
        > 0.00001
    ):
        raise ArithmeticError("Unreconciled cash flow")
    return dict(
        pnl_chf=pnl,
        basis_chf=basis * x1,
        funding_chf=paid * x1,
        trading_cost_chf=trading * x1,
        currency_chf=currency,
        fx_cost_chf=fx_drag,
        usdt_entered=used,
        usdt_exited=final_usdt,
        units=qty,
        settled_funding_events=count,
        spot_in=s0,
        futures_in=f0,
        spot_out=s1,
        futures_out=f1,
        fx_in=x0,
        fx_out=x1,
        min_margin_after_exit_fee_pct=100 * min_margin,
        stressed_min_margin_pct=100 * min_stressed,
        additional_shock_breach=stress,
        forced_exit=original.utc(forced) if forced is not None else None,
    )


def run(starts, data, fx, decisions, *, shadow_cash, stress):
    factor = 2 if stress else 1
    fees = (0.0015 * factor, 0.0008 * factor, 0.0030 * factor)
    cash = dict.fromkeys(ASSETS, 5000.0)
    spent, rows = [], []
    previous_usdt = 0.0
    previous_qty = {}
    timeline = sorted(decisions)
    for t in starts:
        last = bisect_right(timeline, t) - 1
        if last < 0:
            raise RuntimeError("Missing prior weekly effective allocation")
        weekly_cash = not any(decisions[timeline[last]])
        remaining = 0.01 * fx["USDT"][t - WEEK][2] - previous_usdt
        if remaining < 0:
            raise ArithmeticError("Terminal FX exceeds the shared prior-week volume")
        previous_usdt = 0.0
        period = dict(
            start=original.utc(t),
            end=original.utc(t + HOLD),
            weekly_effective_at=original.utc(timeline[last]),
            weekly_cash=weekly_cash,
            assets={},
        )
        previous = sum(cash.values())
        for a in ASSETS:
            known = known_interest(data[a], t)
            required = hurdle(data[a], t, *fees)
            row = dict(
                historical_funding_usdt_per_unit=known,
                required_usdt_per_unit=required,
                position=None,
            )
            if known > required and (weekly_cash or not shadow_cash):
                position = episode(
                    data[a],
                    t,
                    cash[a],
                    remaining,
                    fx["USDT"],
                    fees,
                    previous_qty.get(a, 0),
                )
                if position:
                    remaining -= position["usdt_entered"]
                    cash[a] += position["pnl_chf"]
                    row["position"] = position
                    spent.append(position)
                    previous_usdt += position["usdt_exited"]
            previous_qty[a] = (
                row["position"]["units"]
                if row["position"] and row["position"]["forced_exit"] is None
                else 0
            )
            period["assets"][a] = row
        period["pnl_chf"] = sum(cash.values()) - previous
        period["equity_chf"] = sum(cash.values())
        period["active"] = any(
            v["position"] is not None for v in period["assets"].values()
        )
        rows.append(period)
    if previous_usdt > 0.01 * fx["USDT"][starts[-1] + HOLD - WEEK][2]:
        raise ArithmeticError("Final conversion exceeds prior-week volume")
    split = {}
    for label, lo, hi in (
        ("2021_22", 2021, 2022),
        ("2023_24", 2023, 2024),
        ("2025_26", 2025, 2026),
    ):
        subset = [r for r in rows if lo <= int(r["start"][:4]) <= hi]
        split[label] = dict(
            blocks=len(subset),
            active=sum(r["active"] for r in subset),
            net_chf=round(sum(r["pnl_chf"] for r in subset), 2) if subset else None,
        )
    references = {"CHF": 0}
    for name in ("USD", "USDT"):
        x0 = fx[name][starts[0]][0]
        x1 = fx[name][starts[-1] + HOLD][0]
        references[name] = round(
            10000 * (x1 * (1 - fees[2]) / (x0 * (1 + fees[2])) - 1), 2
        )
    peak = 10000.0
    dd = 0.0
    for r in rows:
        peak = max(peak, r["equity_chf"])
        dd = max(dd, 1 - r["equity_chf"] / peak)
    return dict(
        net_chf=round(sum(cash.values()) - 10000, 2),
        active_blocks=sum(r["active"] for r in rows),
        neg_blocks=sum(r["pnl_chf"] < -0.00001 for r in rows),
        weekly_cash_blocks=sum(r["weekly_cash"] for r in rows),
        episodes=len(spent),
        forced_exits=sum(p["forced_exit"] is not None for p in spent),
        stressed_breaches=sum(p["additional_shock_breach"] for p in spent),
        endpoint_drawdown_pct=round(100 * dd, 4),
        references=references,
        attribution={
            k: round(sum(p[k] for p in spent), 2)
            for k in (
                "basis_chf",
                "funding_chf",
                "currency_chf",
                "trading_cost_chf",
                "fx_cost_chf",
            )
        },
        by_entry_cohort=split,
        periods=rows,
    )


def study(blob):
    data, fx = tape(blob)
    starts, coverage = intervals(data, fx)
    report = json.loads(original.REPORT.read_bytes())
    decisions = {
        int(datetime.fromisoformat(r["intended_open"]).timestamp()): r["weights"]
        for r in report["scenarios"]["60"]["classical_exact"]["decisions"]
    }
    if not starts:
        raise ValueError("No verifiable contiguous intervals")
    runs = {
        name: {
            cost: run(starts, data, fx, decisions, shadow_cash=only, stress=high)
            for cost, high in (("base", False), ("double", True))
        }
        for name, only in (("standalone", False), ("weekly_cash_only", True))
    }
    overlay = runs["weekly_cash_only"]
    checks = dict(
        positive_at_both_costs=all(r["net_chf"] > 0 for r in overlay.values()),
        at_least_ten_active_base=overlay["base"]["active_blocks"] >= 10,
        no_historical_liquidations=all(not r["forced_exits"] for r in overlay.values()),
    )
    return dict(
        protocol_sha256=hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),
        futures_sha256=digest(blob),
        spot_fx_archive_sha256=hashlib.sha256(SPOT_ARCHIVE.read_bytes()).hexdigest(),
        usd_archive_sha256=hashlib.sha256(original.ARCHIVE.read_bytes()).hexdigest(),
        weekly_decisions_sha256=digest(decisions),
        first_start=original.utc(starts[0]),
        final_end=original.utc(starts[-1] + HOLD),
        coverage=coverage,
        runs=runs,
        promotion_checks=checks,
        passes=all(checks.values()),
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--capture", action="store_true")
    args = cli.parse_args()
    if args.capture:
        if ARCHIVE.exists():
            cli.error("Frozen data already exist")
        ARCHIVE.write_bytes(gzip.compress(original.encode(capture()), mtime=0))
    result = study(json.loads(gzip.decompress(ARCHIVE.read_bytes())))
    REPORT.write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(
        result["first_start"],
        result["final_end"],
        result["coverage"]["scheduled"],
        result["coverage"]["complete"],
    )
    for mode, cases in result["runs"].items():
        for why, r in cases.items():
            print(
                mode,
                why,
                {
                    k: r[k]
                    for k in (
                        "net_chf",
                        "active_blocks",
                        "neg_blocks",
                        "episodes",
                        "forced_exits",
                        "stressed_breaches",
                        "references",
                        "attribution",
                        "by_entry_cohort",
                    )
                },
            )
    print(result["promotion_checks"])


if __name__ == "__main__":
    main()
