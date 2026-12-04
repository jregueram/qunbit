"""Reconcile corrected intraday replays against the recorded volume of each execution bar."""

import argparse
import gzip
import hashlib
import json
from collections import defaultdict
from decimal import Decimal
from statistics import median

from market_replay import cost_guard_study as harness, entry_fee_quarters as quarters
from market_replay import kraken_quarter_inputs as src
from paper_trading.v2_market import SCALE, stamp
from paper_trading.v2_sizing import value

PARTICIPATION = Decimal("0.005")
ARCHIVE_HASH = "9a1b29a9b570963effbe62a38ae54fb0d48408c571d1f7fc9b5874b50f6588f8"
PROTOCOL = src.ROOT / "docs" / "CAPACIDAD_VELAS_PROTOCOLO.md"
OUTPUT = src.ROOT / "docs" / "CAPACIDAD_VELAS.json"


def reconcile(result, fills, times, rows, bounded, first):
    """Rebuild cash and close exposure, independently of the modeled order book."""
    events = defaultdict(list)
    for filled_at, asset, side, quantity, gross, fee, origin in fills:
        if filled_at != origin + (harness.INTERVAL if bounded else 0):
            raise ValueError("El fill se contabilizó en otra frontera de vela")
        if side not in ("buy", "sell") or quantity <= 0 or gross <= 0 or fee < 0:
            raise ValueError("Recibo inválido")
        events[origin].append((asset, side, quantity, gross, fee))

    positions = dict.fromkeys(rows, 0)
    cash, fees, turnover, buys, sells = harness.INITIAL, 0, 0, 0, 0
    excess_cap = excess_total = 0
    peak_volume_share = Decimal(0)
    exposure_sum, exposure_max = 0.0, 0.0
    for i in range(first, len(times)):
        per_asset = defaultdict(int)
        purchase_spend = 0
        initial_cash = cash
        for asset, side, qty, gross, fee in events.pop(times[i], []):
            if side == "buy":
                positions[asset] += qty
                cash -= gross + fee
                purchase_spend += gross + fee
                buys += 1
            else:
                positions[asset] -= qty
                cash += gross - fee
                sells += 1
            if positions[asset] < 0 or cash < 0:
                raise ValueError("El diario creó un saldo negativo")
            fees += fee
            turnover += gross
            per_asset[asset] += qty
        if bounded and purchase_spend > initial_cash:
            raise ValueError("Compra financiada con una venta de esa misma vela")
        for asset, qty in per_asset.items():
            volume = Decimal(rows[asset][i][6])
            if not rows[asset][i][7] or volume <= 0:
                raise ValueError("Fill en un intervalo sin volumen o negocios")
            units = Decimal(qty) / SCALE
            excess_cap += units > PARTICIPATION * volume
            excess_total += units > volume
            peak_volume_share = max(peak_volume_share, units / volume)
        inventory = sum(value(positions[a], Decimal(rs[i][4])) for a, rs in rows.items())
        exposure = 100 * inventory / (cash + inventory)
        exposure_sum += exposure
        exposure_max = max(exposure, exposure_max)

    if events or (bounded and excess_cap):
        raise ValueError("Fill fuera del horizonte o por encima del volumen disponible")
    marked = cash + inventory - harness.INITIAL
    if (marked != int(Decimal(str(result["ending_marked_pl_usd"])) * 100)
            or fees != int(Decimal(str(result["fees_paid_usd"])) * 100)
            or turnover != int(Decimal(str(result["turnover_usd"])) * 100)
            or (buys, sells) != (result["buys"], result["sells"])):
        raise ValueError("El P/L, las comisiones o el número de fills no concuerdan")
    residual = {}
    for asset, n in positions.items():
        if n:
            depth = PARTICIPATION * median(Decimal(r[6]) for r in rows[asset][-12:])
            units = Decimal(n) / SCALE
            residual[asset] = dict(units=str(units), modeled_depth=str(depth),
                                   exceeds_depth=units > depth)
    return {
        "buys": buys, "sells": sells, "actual_fees_usd": fees / 100, "turnover_usd": turnover / 100,
        "ending_cash_usd": cash / 100, "ending_inventory_usd": inventory / 100,
        "marked_net_usd": marked / 100, "flat_final_net_usd": None if residual else marked / 100,
        "estimated_liquidation_net_usd": result["liquidation_net_pl_usd"],
        "estimated_final_exit_cost_usd": result.get("estimated_final_exit_cost_usd"),
        "modeled_spread_slippage_and_rounding_usd": result.get("modeled_spread_slippage_and_rounding_usd"),
        "execution_rejections": result.get("execution_rejections", {}),
        "terminal_holdings": residual,
        "max_marked_drawdown_pct": result["max_marked_drawdown_pct"],
        "mean_close_exposure_pct": round(exposure_sum / (len(times) - first), 6),
        "max_close_exposure_pct": round(exposure_max, 6),
        "fill_asset_bars_above_participation": excess_cap,
        "fill_asset_bars_above_entire_volume": excess_total,
        "largest_fill_pct_of_bar": round(float(peak_volume_share * 100), 6),
        "fill_trace_sha256": result["fill_trace_sha256"],
    }


def study():
    archive = src.ARCHIVE.read_bytes()
    if hashlib.sha256(archive).hexdigest() != ARCHIVE_HASH:
        raise ValueError("Las entradas difieren del archivo registrado")
    windows = json.loads(gzip.decompress(archive))["windows"]
    weeks = {}
    for start in src.STARTS:
        times, rows, coverage = quarters.align(windows[str(start)], start)
        scenarios = {}
        for label in ("paper_10bp", "sensitivity_80bp"):
            cost = harness.SCENARIOS[label]
            treatments = {}
            for mode, participation in (("estimated_depth", None), ("realized_volume_cap", PARTICIPATION)):
                kwargs = dict(fill_participation=participation, return_tape=True)
                arms = {}
                for name in ("previous", "reserved", "passive"):
                    if name == "passive":
                        result, tape = quarters.buy_and_hold(times, rows, cost, **kwargs)
                    else:
                        result, tape = quarters.run_rule(times, rows, name == "reserved", cost, **kwargs)
                    arms[name] = reconcile(result, tape["fills"], times, rows,
                                           participation is not None, src.WARM)
                arms["cash"] = {"marked_net_usd": 0.0, "flat_final_net_usd": 0.0}
                for record in arms.values():
                    record["excess_cash_usd"] = record["marked_net_usd"]
                    record["excess_passive_usd"] = round(
                        record["marked_net_usd"] - arms["passive"]["marked_net_usd"], 2
                    )
                treatments[mode] = arms
            a, b = treatments["estimated_depth"], treatments["realized_volume_cap"]
            scenarios[label] = {
                **treatments,
                "delta_marked_usd": {name: round(b[name]["marked_net_usd"] - arm["marked_net_usd"], 2)
                                     for name, arm in a.items()},
            }
        weeks[stamp(start)] = dict(intervals=len(times)-src.WARM, coverage=coverage, scenarios=scenarios)
    return {
        "input_sha256": ARCHIVE_HASH, "protocol_sha256": hashlib.sha256(
            PROTOCOL.read_text(encoding="utf-8").encode()).hexdigest(),
        "currency": "USD", "initial_capital_usd": harness.INITIAL / 100, "participation": str(PARTICIPATION),
        "weeks": weeks,
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--verify", action="store_true")
    args = cli.parse_args()
    data = study()
    if args.verify:
        if json.loads(OUTPUT.read_bytes()) != data:
            raise ValueError("La reproducción difiere del resultado guardado")
        print("Reproducción completa de las cuatro semanas y ambos escenarios")
    else:
        with OUTPUT.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.write("\n")
        print(OUTPUT.name)


if __name__ == "__main__":
    main()
