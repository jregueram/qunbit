"""Reproduce the preregistered monthly directional BTC/ETH study from frozen public data."""

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
import gzip
import hashlib
import json
import math

from market_replay import perpetual_carry as source

ASSETS = source.ASSETS
DAY, WEEK, SLOT = source.DAY, source.WEEK, source.SLOT
PROTOCOL = source.ROOT / "docs/PERP_TREND_PROTOCOL.md"
REPORT = source.ROOT / "docs/PERP_TREND_STUDY.json"
CAPITAL = 10_000.0
STEPS = {"BTC": .001, "ETH": .01}
BRANCHES = ("long_short", "long_only", "passive_long", "cash")
FIELDS = ("direction", "funding", "currency", "futures_cost", "fx_cost", "isolated_floor")
date = source.original.utc


def thursday(year, month):
    day = datetime(year, month, 1, tzinfo=UTC)
    return int((day + timedelta(days=(3 - day.weekday()) % 7)).timestamp())


def signal(series, start):
    month = datetime.fromtimestamp(start, UTC)
    cut = start - DAY
    old = thursday(month.year - 1, month.month) - DAY
    first = series["futures"][old - DAY]["close"]
    last = series["futures"][cut - DAY]["close"]
    payment = 0.0
    count = 0
    for boundary in range(old, cut + SLOT, SLOT):
        event = series["events"][boundary]
        if old < event["time"] < cut:
            if not event["mark"]:
                raise ValueError("missing_signal_funding_mark")
            payment += event["usd_per_unit"]
            count += 1
    return dict(cutoff=date(cut), from_cutoff=date(old), first=first, last=last,
                funding_per_unit=payment, funding_payments=count,
                net_return=(last - first - payment) / first)


def windows(data, fx):
    dates = [thursday(y, m) for y in range(2021, 2027) for m in range(1, 13)
             if thursday(y, m) < datetime(2026, 11, 30, tzinfo=UTC).timestamp()]
    errors = {}
    examined = []
    for start, end in zip(dates, dates[1:]):
        reasons = []
        signals = {}
        if any(w not in fx for w in range(start - WEEK, end + WEEK, WEEK)):
            reasons.append("USDTCHF_week_missing")
        for asset, series in data.items():
            try:
                signals[asset] = signal(series, start)
            except (KeyError, ValueError):
                reasons.append(asset + "_missing_signal_price_or_settlement")
            if any(d not in series[source_name] for d in range(start - DAY, end + DAY, DAY)
                   for source_name in ("futures", "marks")):
                reasons.append(asset + "_missing_daily_data")
            if any(not series["events"].get(slot, {}).get("mark")
                   for slot in range(start + SLOT, end + SLOT, SLOT)):
                reasons.append(asset + "_missing_holding_settlement_mark")
        if reasons:
            errors[start] = reasons
        examined.append((start, end, signals))
    after = max(errors, default=0)
    eligible = [w for w in examined if w[0] > after]
    return eligible, dict(scheduled=len(examined), complete=len(eligible),
                          excluded={date(t): why for t, why in errors.items()},
                          contiguous_suffix_rule=True)


def load():
    raw = json.loads(gzip.decompress(source.ARCHIVE.read_bytes()))
    data, _ = source.tape(raw)
    blob = json.loads(gzip.decompress(source.SPOT_ARCHIVE.read_bytes()))
    # tape() has verified the shared FX series identity, every observation and its digest.
    fx = {int(r[0]): dict(open=float(r[1]), high=float(r[2]), low=float(r[3]),
                          close=float(r[4]), volume=float(r[6])) for r in blob["FX"]["rows"]}
    return data, fx


def direction(branch, value):
    if branch == "cash":
        return 0
    if branch == "passive_long" or value > 0:
        return 1
    return -1 if branch == "long_short" and value < 0 else 0


def sleeve(asset, series, fx, start, end, sig, sign, equity, fee, spare):
    future_fee, fx_fee = fee
    exchange, terminal_fx = fx[start]["open"], fx[end]["open"]
    native = series["futures"]
    f0 = native[start]["open"]
    collateral = min(.10 * equity / (exchange * (1 + fx_fee)), spare["fx"])
    notional = min(.05 * equity / exchange, collateral)
    units = min(notional / max(f0, sig["last"]),
                max(0, .01 * native[start - DAY]["volume"] - spare[asset]))
    qty = math.floor(units / STEPS[asset]) * STEPS[asset]
    if not sign or qty * f0 < 100:
        return None
    fx_paid = collateral * exchange * (1 + fx_fee)
    entry_fee = qty * f0 * future_fee
    funding = 0.0
    exit_day = end
    margin_ratio = shock_ratio = math.inf
    reason = "monthly"
    bounds = {}
    peak_chf = qty * f0 * exchange
    count = 0
    for day in range(start, end, DAY):
        candle = series["marks"][day]
        week = day // WEEK * WEEK
        payments = [-sign * qty * series["events"][slot]["usd_per_unit"]
                    for slot in range(day + SLOT, day + DAY + 1, SLOT)]
        adverse = candle["low"] if sign > 0 else candle["high"]
        favorable = candle["high"] if sign > 0 else candle["low"]
        before_credit = collateral - entry_fee + funding + sum(min(0, x) for x in payments)
        upper_base = collateral - entry_fee + funding + sum(max(0, x) for x in payments)

        def marked(principal, price):
            return principal + sign * qty * (price - f0) - future_fee * qty * price

        worst = marked(before_credit, adverse)
        best = marked(upper_base, favorable)
        shock = adverse * (.70 if sign > 0 else 1.30)
        daily_ratio = worst / (qty * adverse)
        margin_ratio = min(margin_ratio, daily_ratio)
        shock_ratio = min(shock_ratio, marked(before_credit, shock) / (qty * shock))
        low, high = bounds.get(week, (math.inf, 0))
        bounds[week] = (min(low, max(0, worst) * fx[week]["low"] * (1 - fx_fee)),
                        max(high, max(0, best) * fx[week]["high"] * (1 - fx_fee)))
        peak_chf = max(peak_chf, qty * max(candle["high"], native[day]["high"]) * fx[week]["high"])
        funding += sum(payments)
        count += len(payments)
        if daily_ratio < .05 or candle["close"] >= 1.5 * f0:
            reason = "maintenance" if daily_ratio < .05 else "native_exposure_stop"
            exit_day = day + DAY
            break
    f1 = native[exit_day]["open"]
    peak_chf = max(peak_chf, qty * f1 * (terminal_fx if exit_day == end
                                        else fx[exit_day // WEEK * WEEK]["high"]))
    exit_fee = qty * f1 * future_fee
    price_pnl = sign * qty * (f1 - f0)
    raw_cash = collateral + price_pnl + funding - entry_fee - exit_fee
    usdt = max(0, raw_cash)
    for day in range(exit_day, end, DAY):
        week = day // WEEK * WEEK
        low, high = bounds.get(week, (math.inf, 0))
        bounds[week] = (min(low, usdt * fx[week]["low"] * (1 - fx_fee)),
                        max(high, usdt * fx[week]["high"] * (1 - fx_fee)))
    fx_received = usdt * terminal_fx * (1 - fx_fee)
    parts = dict(direction=price_pnl * terminal_fx, funding=funding * terminal_fx,
                 currency=collateral * (terminal_fx - exchange),
                 futures_cost=-(entry_fee + exit_fee) * terminal_fx,
                 fx_cost=-fx_fee * (collateral * exchange + usdt * terminal_fx),
                 isolated_floor=(usdt - raw_cash) * terminal_fx)
    if not math.isclose(sum(parts.values()), fx_received - fx_paid, abs_tol=1e-8):
        raise ArithmeticError("CHF attribution and return disagree")
    return dict(asset=asset, sign=sign, quantity=qty, initial_notional_chf=qty * f0 * exchange,
                collateral_usdt=collateral, chf_paid=fx_paid, terminal_usdt=usdt,
                returned_chf=fx_received, net_chf=fx_received - fx_paid,
                entry=f0, exit=f1, exit_at=exit_day, reason=reason,
                payments=count, min_margin_ratio=margin_ratio, shock_ratio=shock_ratio,
                insolvency=raw_cash < 0, peak_notional_chf_bound=peak_chf,
                past_volume_exit_breach=qty > .01 * native[exit_day - DAY]["volume"],
                attribution=parts, bounds=bounds)


def portfolio(periods, data, fx, branch, stress):
    fee = (.002, .006) if stress else (.001, .003)
    equity = peak = gross_peak = CAPITAL
    worst = dd_bound = peak_share = 0.0
    carry_volume = dict(fx=0, BTC=0, ETH=0)
    monthly, warnings = [], Counter()
    annual, sides, parts = defaultdict(float), defaultdict(float), defaultdict(float)
    observed_directions = defaultdict(lambda: {"episodes": 0, "net_chf": 0.0})
    for start, end, sig in periods:
        available = .01 * fx[start - WEEK]["volume"] - carry_volume["fx"]
        spare = dict(carry_volume, fx=max(0, available))
        legs = []
        for a in ASSETS:
            sign = direction(branch, sig[a]["net_return"])
            leg = sleeve(a, data[a], fx, start, end, sig[a], sign, equity, fee, spare)
            if leg:
                spare["fx"] -= leg["collateral_usdt"]
                legs.append(leg)
        cash = equity - sum(r["chf_paid"] for r in legs)
        if cash < .80 * equity - 1e-8:
            raise ArithmeticError("Used shared reserve")
        for w in range(start, end, WEEK):
            low = cash + sum(r["bounds"][w][0] for r in legs)
            high = cash + sum(r["bounds"][w][1] for r in legs)
            gross_peak = max(gross_peak, high)
            dd_bound = max(dd_bound, 1 - low / gross_peak)
        for r in legs:
            ratio = r["peak_notional_chf_bound"] / cash
            peak_share = max(peak_share, ratio)
            warnings.update(key for key, failed in {
                "ten_percent_exposure": ratio > .10, "maintenance": r["min_margin_ratio"] < .05,
                "stressed_maintenance": r["shock_ratio"] < .05, "insolvency": r["insolvency"],
                "future_exit_volume": r["past_volume_exit_breach"]}.items() if failed)
            sides["long" if r["sign"] > 0 else "short"] += r["net_chf"]
            side = "long" if r["sign"] > 0 else "short"
            contract = data[r["asset"]]["futures"]
            final_native_chf = contract[end]["open"] * fx[end]["open"]
            initial_native_chf = contract[start]["open"] * fx[start]["open"]
            realized = "fell" if final_native_chf < initial_native_chf else "flat_or_rose"
            group = observed_directions[side + "_contract_in_chf_" + realized]
            group["episodes"] += 1
            group["net_chf"] += r["net_chf"]
            for name in FIELDS:
                parts[name] += r["attribution"][name]
            r.pop("bounds")
        carry_volume = dict(fx=sum(r["terminal_usdt"] for r in legs), BTC=0, ETH=0)
        if carry_volume["fx"] > .01 * fx[end - WEEK]["volume"]:
            warnings["fx_exit_volume"] += 1
        for r in legs:
            if r["exit_at"] == end:
                carry_volume[r["asset"]] = r["quantity"]
            r["exit_at"] = date(r["exit_at"])
        result = cash + sum(r["returned_chf"] for r in legs)
        net = result - equity
        annual[date(start)[:4]] += net
        monthly.append(dict(start=date(start), end=date(end), open_chf=equity,
                            close_chf=result, net_chf=net, legs=legs))
        equity = result
        peak = max(peak, equity)
        gross_peak = max(gross_peak, equity)
        dd_bound = max(dd_bound, 1 - equity / gross_peak)
        worst = max(worst, 1 - equity / peak)
    return dict(net_chf=equity-CAPITAL, closing_chf=equity, worst_monthly_dd=worst,
                conservative_weekly_dd_bound=dd_bound, peak_notional_over_retained_chf=peak_share,
                warnings=dict(warnings), by_entry_year_chf=dict(annual),
                by_direction_chf=dict(sides), attribution_chf=dict(parts),
                ex_post_contract_direction=dict(observed_directions),
                months_with_short=sum(any(l["sign"] < 0 for l in m["legs"]) for m in monthly),
                months=monthly)


def study():
    data, fx = load()
    eligible, coverage = windows(data, fx)
    if len(eligible) < 2:
        raise ValueError("Insufficient common verified monthly history")
    middle = len(eligible) // 2
    runs = {}
    for label, sequence in (("full", eligible), ("first", eligible[:middle]),
                            ("second", eligible[middle:])):
        runs[label] = {case: {branch: portfolio(sequence, data, fx, branch, stress)
                              for branch in BRANCHES}
                       for case, stress in (("base", False), ("stress", True))}
    halves = [runs[x]["stress"] for x in ("first", "second")]
    checks = dict(twelve_months=len(eligible) >= 12,
                  six_short_months=runs["full"]["stress"]["long_short"]["months_with_short"] >= 6,
                  two_short_months_each=all(h["long_short"]["months_with_short"] >= 2 for h in halves),
                  positive_stress_each=all(h["long_short"]["net_chf"] > 0 for h in halves),
                  beats_long_only_stress_each=all(h["long_short"]["net_chf"] > h["long_only"]["net_chf"]
                                                  for h in halves),
                  sound_margin_capacity_and_cap=all(not group["long_short"]["warnings"]
                                                    for cohort in runs.values() for group in cohort.values()))
    paths = [PROTOCOL, source.ARCHIVE, source.SPOT_ARCHIVE, source.original.ARCHIVE]
    return dict(input_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
                first=date(eligible[0][0]), split=date(eligible[middle][0]), last=date(eligible[-1][1]),
                coverage=coverage, signals={date(t): s for t, _, s in eligible},
                runs=runs, checks=checks, qualifies_for_shadow=all(checks.values()))


if __name__ == "__main__":
    result = study()
    REPORT.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(result["first"], result["split"], result["last"], result["coverage"]["complete"])
    for name, run in result["runs"].items():
        for stress, branches in run.items():
            print(name, stress, {b: round(r["net_chf"], 2) for b, r in branches.items()})
    print(result["checks"])
