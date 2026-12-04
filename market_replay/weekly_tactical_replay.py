"""Conditional public USD experiment and prospective, read-only CHF fill attribution."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
import gzip
import hashlib
import json
from pathlib import Path
import os
import sqlite3
from statistics import median
import time
from unittest.mock import patch

from agents.analysts import technical
from backend.verdicts import readonly
from market_replay import cost_guard_study as harness, entry_fee_quarters as prior
from market_replay import kraken_quarter_inputs as src
from paper_trading import v2_opportunities, v2_sizing, weekly_budget
from paper_trading.entry_fees import entry_reserve
from paper_trading.v2_market import SCALE, stamp


ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "docs" / "WEEKLY_TACTICAL_REPLAY_INPUT.json.gz"
OUTPUT = ROOT / "docs" / "WEEKLY_TACTICAL_REPLAY.json"
PROTOCOL = ROOT / "docs" / "WEEKLY_TACTICAL_REPLAY_PROTOCOL.md"
STARTS = tuple(int(datetime.fromisoformat(d + "T00:00:00+00:00").timestamp())
               for d in ("2025-02-10", "2025-05-12", "2025-08-11", "2025-11-10"))
START_FORWARD = datetime(2026, 12, 3, 16, tzinfo=timezone.utc).timestamp()
COST = dict(full_spread_bp=10, slippage_bp=5, fee_bp=80)
RULE_FILE = Path(weekly_budget.__file__)
LOADED_RULE_HASH = hashlib.sha256(RULE_FILE.read_bytes()).hexdigest()


class Defensive:
    def buy_policy(self, asset, kind, now):
        return dict(allow=False, source="weekly_crypto_regime", cap_pct=0, crypto_cap_pct=0)


def budget(db, asset, factor, now):
    """A controlled input to the policy, explicitly not a historic committee verdict."""
    verdict = dict(asset=asset, side="buy", applied=1, factor=factor, veto=False) if factor else None
    return weekly_budget.effective(db, Defensive(), asset, "crypto", now, verdict, "core/" + asset)


def room_cents(wallet, marks, asset, policy):
    equity = wallet.equity(marks)
    held = sum(v2_sizing.value(wallet.units[a], mark) for a, mark in marks.items())
    asset_value = v2_sizing.value(wallet.units[asset], marks[asset])
    return max(0, min(wallet.cash, int(D(str(policy["cap_pct"])) * equity / 100) - asset_value,
                      int(D(str(policy["crypto_cap_pct"])) * equity / 100) - held))


def settle(db, wallet, orders, actual, opens, now, factor, counts):
    for asset, order in sorted(orders.items(), key=lambda item: (item[1]["side"] != "sell", item[0])):
        # Quantity limits may use realized interval volume only for the fill upper bound.
        n = min(order["qty"], int(D(actual[asset][6]) * D(".005") * SCALE))
        if not n or not actual[asset][7]:
            counts["no_fill_volume"] += 1
            continue
        book = harness.make_book(opens[asset], order["depth"], now, COST["full_spread_bp"])
        side = order["side"]
        _, gross, fee = v2_sizing.amount(book, side, n)
        if side == "buy":
            policy = budget(db, asset, factor, now)
            eq = wallet.equity(opens)
            projected = eq + v2_sizing.value(n, book.mid) - gross - fee
            asset_after = v2_sizing.value(wallet.units[asset] + n, book.mid)
            basket_after = asset_after + sum(v2_sizing.value(q, opens[a]) for a, q in wallet.units.items() if a != asset)
            if (not policy["allow"] or not projected > 0
                or 100 * asset_after > D(str(policy["cap_pct"])) * projected
                or 100 * basket_after > D(str(policy["crypto_cap_pct"])) * projected):
                counts["budget_rechecked_at_fill"] += 1
                continue
        old_count = len(wallet.fills)
        old_units = wallet.units[asset]
        wallet.settle({asset: {**order, "qty": n}}, actual, opens, now, COST)
        if len(wallet.fills) != old_count:
            weekly_budget.record_fill(db, asset=asset, route="core/" + asset, side=side, prior_units=old_units,
                                      units=n, gross=gross, fee=fee, now=now,
                                      market=dict(venue="kraken", base=asset, quote="USD"))


def replay(times, rows, factor):
    w, pending, counts = harness.Wallet(), {}, Counter()
    max_evidence_days = 0
    with closing(sqlite3.connect(":memory:")) as db, patch.object(v2_sizing, "FEE", D(".008")), (
        patch.object(weekly_budget, "entry_reserve", lambda row: entry_reserve(row, settlement="USD"))
    ):
        db.executescript(weekly_budget.SCHEMA)
        for i in range(src.WARM, len(times)):
            t = times[i]
            close = t + 300
            data = {a: series[i] for a, series in rows.items()}
            opens = {a: D(row[1]) for a, row in data.items()}
            w.mark(opens, t)
            settle(db, w, pending, data, opens, t, factor, counts)
            pending = {}
            marks = {a: D(row[4]) for a, row in data.items()}
            w.mark(marks, close - .001)
            depths = {a: D(".005") * median(D(bar[6]) for bar in series[i-11:i+1]) for a, series in rows.items()}
            for asset, series in rows.items():
                if depths[asset] <= 0 or data[asset][7] <= 0:
                    continue
                history = [float(bar[4]) for bar in series[i-32:i]]
                book = harness.make_book(marks[asset], depths[asset], close, COST["full_spread_bp"])
                side = technical({"history": {asset: history + [float(book.mid)]}})[1]["signals"][asset]
                if side == "hold" or (side == "sell" and not w.units[asset]):
                    continue
                policy = budget(db, asset, factor, close) if side == "buy" else None
                cash = w.cash
                if policy is not None:
                    if not policy["allow"]:
                        continue
                    if policy["budget_mode"] == "validated":
                        raise ValueError("A seven-day fresh sleeve cannot earn twenty complete days")
                    max_evidence_days = max(max_evidence_days, policy["evidence_days"])
                    cash = room_cents(w, marks, asset, policy)
                    if cash < 100:
                        continue
                scan = v2_opportunities.scan(
                    asset, history, book, now=close, signal=side, cash_chf=cash / 100,
                    equity_chf=w.equity(marks) / 100, held_units=str(D(w.units[asset]) / SCALE), can_buy=True,
                    committee_factor=factor if side == "buy" else 1.0,
                    tactical_buy_target_pct=policy["cap_pct"] if policy else None,
                    cost_guard=True, confirm_signal_cost=True,
                    cost_reserve=entry_reserve(dict(venue="kraken", base=asset, quote="USD"), settlement="USD")
                    if policy else None)
                chosen = scan["selected"]
                if chosen:
                    pending[asset] = dict(side=side, qty=int(D(chosen["quantity"]) * SCALE),
                                          depth=depths[asset], from_close=close)
        result = w.summary(marks, depths, close, COST)
        ratios = result["inventory_multiple_of_final_modeled_depth"]
        result["final_exit_depth_supported"] = all(r is not None and r <= 1 for r in ratios.values())
        result["max_evidence_days_at_decision"] = max_evidence_days
        result["graduated"] = False
        result["additional_rejections"] = dict(counts)
        result["remaining_positions_at_final_liquidation"] = len(ratios)
        result["fees_including_terminal_sale_usd"] = round((sum(w.fees.values()) + sum(
            v2_sizing.amount(harness.make_book(marks[a], depths[a], close, COST["full_spread_bp"]), "sell", n)[2]
            for a, n in w.units.items() if n)) / 100, 2)
        result["max_drawdown_including_liquidation_pct"] = round(
            max(w.worst_dd, 100 * (1 - (harness.INITIAL + result["liquidation_net_pl_usd"] * 100) / w.peak)), 5)
        return result


def public_study():
    if not INPUT.exists():
        with patch.object(src, "STARTS", STARTS):
            data = src.capture()
        with INPUT.open("xb") as file:
            file.write(gzip.compress(harness.canonical(data), mtime=0))
    blob = INPUT.read_bytes()
    raw = json.loads(gzip.decompress(blob))
    if set(raw["windows"]) != {str(t) for t in STARTS}:
        raise ValueError("Unexpected archive window")
    weeks = {}
    for start in STARTS:
        times, rows, coverage = prior.align(raw["windows"][str(start)], start)
        weeks[stamp(start)] = dict(coverage=coverage, strict_net_usd=0, cash_net_usd=0,
                                   without_committee_net_usd=0,
                                   conditional={str(f): replay(times, rows, f) for f in (.5, 1.)})
    if hashlib.sha256(RULE_FILE.read_bytes()).hexdigest() != LOADED_RULE_HASH:
        raise RuntimeError("The weekly rule changed during this replay. Rerun against the saved source.")
    return dict(currency="USD", initial_cash_usd=harness.INITIAL / 100, source=src.SUPPORT,
                cost=COST, protocol_sha256=hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),
                rule_version=weekly_budget.VERSION, rule_sha256=LOADED_RULE_HASH,
                archive_sha256=hashlib.sha256(blob).hexdigest(), weeks=weeks)


def additional(policy):
    if not isinstance(policy, dict):
        return False
    return (policy.get("policy_version") == weekly_budget.VERSION and policy.get("allow") is True
            and policy.get("budget_mode") in ("pilot", "adaptive", "validated")
            and policy.get("source") in ("weekly_trend", "weekly_physical", "weekly_crypto_regime")
            and (policy.get("weekly_asset_pct") == 0 or policy.get("weekly_basket_pct") == 0))


def attribution(events, cutoff):
    """Matched flat-to-flat incremental CHF flows; preserve inherited and mixed inventory."""
    inventory, cycles, totals = Counter(), {}, Counter()
    touched_days = set()
    for when, asset, route, side, qty, gross, fee, rates, policy in sorted(events, key=lambda e: e[0]):
        if when > cutoff:
            break
        if when < START_FORWARD:
            inventory[asset] += qty if side != "sell" else -qty
            continue
        totals["fills_after_start"] += int(side != "fund")
        if asset not in cycles and side == "buy" and route and additional(policy) and inventory[asset] == 0:
            cycles[asset] = dict(route=route, comparable=True, paid=0, proceeds=0, fees=0, reserve=0, known_rates=True)
            totals["started_flat"] += 1
        event = cycles.get(asset)
        if event:
            event["last_fill"] = when
            if side == "buy":
                event["entry_rates"] = rates
            if side == "fund" or route != event["route"] or (side == "buy" and not additional(policy)):
                event["comparable"] = False
            if side != "fund":
                event["fees"] += fee
                if rates is None:
                    event["known_rates"] = False
                else:
                    event["reserve"] += max(fee, v2_sizing.reserved_fee_cents(gross, rates))
                event["paid" if side == "buy" else "proceeds"] += gross
        inventory[asset] += qty if side != "sell" else -qty
        if inventory[asset] < 0:
            raise ValueError("Fill and funding history does not reconstruct nonnegative inventory")
        if event and inventory[asset] == 0:
            cycles.pop(asset)
            if event["comparable"]:
                totals["closed_paired"] += 1
                spread_inclusive_flow = event["proceeds"] - event["paid"]
                totals["paper_net_cents"] += spread_inclusive_flow - event["fees"]
                if event["known_rates"]:
                    totals["reserve_covered"] += 1
                    totals["reserved_net_cents"] += spread_inclusive_flow - event["reserve"]
                touched_days.add(int(when // weekly_budget.DAY))
            else:
                totals["mixed_excluded"] += 1
    closed = totals["closed_paired"]
    report = dict(start_utc=stamp(START_FORWARD), asof_utc=stamp(cutoff),
                status="sin_ciclos_cerrados" if not closed else "cohorte_observada",
                fills_after_start=totals["fills_after_start"], started_flat=totals["started_flat"],
                closed_paired=closed, open_comparable=sum(c["comparable"] for c in cycles.values()),
                mixed_excluded=totals["mixed_excluded"] + sum(not c["comparable"] for c in cycles.values()),
                days_of_closed_observation=len(touched_days), reserve_covered=totals["reserve_covered"],
                strict_cashflow_chf=0 if closed else None, cash_cashflow_chf=0 if closed else None,
                tactical_net_chf=totals["paper_net_cents"] / 100 if closed else None,
                tactical_reserved_net_chf=totals["reserved_net_cents"] / 100 if closed and totals["reserve_covered"] == closed else None)


    open_episodes = {asset: {**cycle, "units": inventory[asset]} for asset, cycle in cycles.items()
                     if cycle["comparable"]}
    return report, open_episodes


def realized(events, cutoff):
    return attribution(events, cutoff)[0]


def read_events(db, asof):
    events = []
    for r in db.execute("SELECT asset,units,at FROM funding WHERE asset!='CHF'"):
        events.append((datetime.fromisoformat(r["at"]).timestamp(), r["asset"], None, "fund", r["units"], 0, 0, None, None))
    for r in db.execute("""SELECT f.at,f.asset,f.side,f.units,f.gross,f.fee,
               json_extract(s.report,'$.'||f.asset||'.weekly_policy') AS policy
             FROM fills f LEFT JOIN scans s ON s.cycle=f.cycle WHERE f.at<=? ORDER BY f.at,f.id""", (asof,)):
        rates = [leg[0] for leg in entry_reserve(dict(venue="kraken", base=r["asset"], quote="CHF"))]
        events.append((r["at"], r["asset"], "core/" + r["asset"], r["side"], r["units"], r["gross"],
                       r["fee"], rates, json.loads(r["policy"]) if r["policy"] else None))
    for r in db.execute("SELECT * FROM market_fills WHERE at<=? ORDER BY at,request_id", (asof,)):
        receipt = json.loads(r["receipt"])
        rates = (receipt.get("cost_schedule") or {}).get("per_side_bps")
        events.append((r["at"], r["wallet_asset"], r["market_key"] if r["origin"] == "automatic" else None,
                       r["side"], r["units"], r["gross"], r["fee"], rates,
                       (receipt.get("committee") or {}).get("weekly_policy")))
    return events


def observe(path, asof):
    with closing(readonly(path)) as db:
        return realized(read_events(db, asof), asof)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forward", type=Path, help="Local authoritative paper SQLite, read-only")
    parser.add_argument("--asof", help="UTC ISO timestamp, must be an observed instant since registration")
    parser.add_argument("--verify", action="store_true", help="Compare the public experiment to its frozen result")
    args = parser.parse_args()
    if args.forward:
        at = datetime.fromisoformat(args.asof) if args.asof else datetime.now(timezone.utc)
        if at.tzinfo is None or not START_FORWARD <= at.timestamp() <= time.time():
            raise ValueError("Prospective cutoff outside observed registered period")
        out = observe(args.forward, at.timestamp())
        directory = args.forward.resolve().parent / "weekly-tactical-study"
        directory.mkdir(exist_ok=True)
        target = directory / (at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + ".json")
        blob = json.dumps(out, indent=2, allow_nan=False) + "\n"
        if target.exists():
            if target.read_text(encoding="utf-8") != blob:
                raise ValueError("The fixed private cutoff was already reported with different evidence")
        else:
            unique = directory / f".{os.getpid()}.{time.time_ns()}.json"
            unique.write_text(blob, encoding="utf-8")
            try:
                os.link(unique, target)
            finally:
                unique.unlink(missing_ok=True)
        print(out["status"], out["closed_paired"], "ciclos completos.")
    else:
        result = public_study()
        if args.verify:
            if result != json.loads(OUTPUT.read_bytes()):
                raise ValueError("Input, rule version or result differs from the frozen report")
        else:
            OUTPUT.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        print(len(result["weeks"]), "semanas contrastadas.")


if __name__ == "__main__":
    main()
