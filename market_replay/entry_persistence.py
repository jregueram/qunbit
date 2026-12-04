"""Reproduce the preregistered two-leg entry contrast on known Kraken development weeks."""

import argparse
from contextlib import nullcontext
from decimal import Decimal
import gzip
import hashlib
import json
from statistics import mean, median
from unittest.mock import patch

from market_replay import entry_fee_quarters as prior
from paper_trading.v2_market import SCALE, stamp
from paper_trading.v2_opportunities import scan
from paper_trading.v2_sizing import value


PROTOCOL = prior.src.ROOT / "docs/CONFIRMACION_TRAMOS_PROTOCOLO.md"
REPORT = prior.src.ROOT / "docs/CONFIRMACION_TRAMOS_RESULTADOS.json"
SCENARIOS = ("sensitivity_80bp", "paper_10bp")


def rising_legs(previous, current):
    """Five previous closes plus this close, split into two and three intervals."""
    return (len(previous) >= 5 and
            Decimal(str(previous[-5])) < Decimal(str(previous[-3])) < current)


def confirmed_scan(asset, history, book, **kwargs):
    if kwargs["signal"] == "buy" and not rising_legs(history, book.mid):
        kwargs["can_buy"] = False
    return scan(asset, history, book, **kwargs)


def exposure(times, rows, fills, start):
    """Observe inventory at every close, including five-minute intervals with zero exposure."""
    units = dict.fromkeys(rows, 0)
    cash = prior.harness.INITIAL
    invested = []
    weights = []
    cursor = 0
    for i in range(start, len(times)):
        while cursor < len(fills) and fills[cursor][0] == times[i]:
            _, asset, side, qty, gross, fee, _ = fills[cursor]
            if side not in ("buy", "sell") or qty <= 0 or gross < 0 or fee < 0:
                raise ValueError("Invalid fill")
            sign = 1 if side == "buy" else -1
            units[asset] += sign * qty
            cash -= sign * gross + fee
            if cash < 0 or units[asset] < 0:
                raise ValueError("Fill exceeds available spot capital")
            cursor += 1
        held = sum(value(qty, Decimal(rows[asset][i][4])) for asset, qty in units.items() if qty)
        invested.append(held)
        weights.append(100 * held / (cash + held))
    if cursor != len(fills) or not invested:
        raise ValueError("Nonchronological fill or missing valuation closes")
    thin = []
    for asset, qty in units.items():
        depth = Decimal(".005") * median(Decimal(row[6]) for row in rows[asset][-12:])
        if qty > depth * SCALE:
            thin.append(asset)
    return {
        "closes": len(invested),
        "invested_closes": sum(n > 0 for n in invested),
        "mean_position_usd": round(mean(invested) / 100, 6),
        "mean_equity_exposed_pct": round(mean(weights), 6),
        "peak_equity_exposed_pct": round(max(weights), 6),
        "terminal_insufficient_depth": sorted(thin),
        "ending_equity_cents": cash + invested[-1],
    }


def arm(times, rows, cost, require_legs):
    context = patch.object(prior.scanner, "scan", confirmed_scan) if require_legs else nullcontext()
    with context:
        result, tape = prior.run_rule(times, rows, True, cost, return_tape=True)
    out = prior.metrics(result)
    fills = tape["fills"]
    holdings = exposure(times, rows, fills, prior.src.WARM)
    if ((holdings["ending_equity_cents"] - prior.harness.INITIAL) / 100 != out["ending_marked_pl_usd"]
            or sum(fill[4] for fill in fills) / 100 != out["turnover_usd"]
            or sum(fill[5] for fill in fills) / 100 != out["fees_paid_usd"]):
        raise ValueError("Fill tape failed reconciliation")
    mean_position = holdings["mean_position_usd"]
    pnl = out["liquidation_net_pl_usd"]
    out.update(holdings)
    out["net_over_mean_position_pct"] = round(100 * pnl / mean_position, 5) if mean_position else None
    out["net_return_pct"] = round(10_000 * pnl / prior.harness.INITIAL, 5)
    out["mean_fill_usd"] = round(out["turnover_usd"] / len(fills), 4) if fills else None
    out["abstained"] = out["buys"] == 0
    return out


def paired_results(weeks, scenario):
    pairs = [week[scenario] for week in weeks.values()]
    summary = {}
    for arm_name in ("reference", "two_legs"):
        sample = [pair[arm_name] for pair in pairs]
        summary[arm_name] = {
            "mean_weekly_net_pl_usd": round(mean(x["liquidation_net_pl_usd"] for x in sample), 4),
            "mean_position_usd": round(mean(x["mean_position_usd"] for x in sample), 6),
            "mean_equity_exposed_pct": round(mean(x["mean_equity_exposed_pct"] for x in sample), 6),
            "worst_drawdown_pct": max(x["max_marked_drawdown_pct"] for x in sample),
            "total_turnover_usd": round(sum(x["turnover_usd"] for x in sample), 2),
            "total_fees_usd": round(sum(x["fees_paid_usd"] for x in sample), 2),
            "total_buys": sum(x["buys"] for x in sample),
            "total_sells": sum(x["sells"] for x in sample),
            "invested_weeks": sum(x["buys"] > 0 for x in sample),
            "terminal_shortfall_weeks": sum(bool(x["terminal_insufficient_depth"]) for x in sample),
        }
    summary["mean_weekly_paired_difference_usd"] = round(mean(p["paired_net_difference_usd"] for p in pairs), 4)
    summary["weeks_above_reference"] = sum(p["paired_net_difference_usd"] > 0 for p in pairs)
    summary["weeks_above_cash"] = sum(p["two_legs"]["liquidation_net_pl_usd"] > 0 for p in pairs)
    return summary


def conclusion(stress):
    variant = stress["two_legs"]
    if not variant["total_buys"]:
        return "abstencion_sin_evidencia_de_inversion"
    if variant["mean_weekly_net_pl_usd"] <= 0 or stress["mean_weekly_paired_difference_usd"] <= 0:
        return "descartada_en_esta_muestra"
    if any(stress[name]["terminal_shortfall_weeks"] for name in ("reference", "two_legs")):
        return "ventaja_sin_liquidacion_completa_acreditada"
    return "requiere_replica_independiente_y_revision_de_riesgo"


def study():
    archived = prior.src.ARCHIVE.read_bytes()
    digest = hashlib.sha256(archived).hexdigest()
    if digest != json.loads(prior.REPORT.read_bytes())["archive_sha256"]:
        raise ValueError("Historical Kraken input has changed")
    data = json.loads(gzip.decompress(archived))
    weeks = {}
    for t in prior.src.STARTS:
        times, rows, _ = prior.align(data["windows"][str(t)], t)
        week = {}
        for scenario in SCENARIOS:
            cost = prior.harness.SCENARIOS[scenario]
            reference = arm(times, rows, cost, False)
            variant = arm(times, rows, cost, True)
            week[scenario] = {
                "reference": reference,
                "two_legs": variant,
                "cash_net_pl_usd": 0,
                "paired_net_difference_usd": round(variant["liquidation_net_pl_usd"] - reference["liquidation_net_pl_usd"], 2),
            }
        weeks[stamp(t)] = week
    summary = {s: paired_results(weeks, s) for s in SCENARIOS}
    return {
        "sample": "four_previously_observed_development_weeks",
        "archive_sha256": digest,
        "protocol_utf8_lf_sha256": hashlib.sha256(PROTOCOL.read_text("utf-8").encode("utf-8")).hexdigest(),
        "ohlcvt_source": prior.src.SUPPORT,
        "starting_usd_per_week": prior.harness.INITIAL / 100,
        "costs_bp": {s: prior.harness.SCENARIOS[s] for s in SCENARIOS},
        "weeks": weeks,
        "summary": summary,
        "decision_at_conservative_costs": conclusion(summary[SCENARIOS[0]]),
        "eligible_for_promotion": False,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Write the reproducible development report")
    args = parser.parse_args()
    result = study()
    if args.write:
        REPORT.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    elif result != json.loads(REPORT.read_bytes()):
        raise SystemExit("Results differ from the saved report")
    print(result["decision_at_conservative_costs"])
