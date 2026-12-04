"""Replay one preregistered exit-cost reserve on frozen weekly CHF prices."""

import argparse
import gzip
import hashlib
import json
import math
from pathlib import Path
from statistics import covariance, fmean, variance

from market_replay import diversified_robustness as ledger
from market_replay import diversified_study as source
from strategies.diversified import BASE_FRICTION, LEGS

PROTOCOL = source.ROOT / "docs/PROTOCOLO_COSTES_CARTERA.md"


def exit_reserve(target, current, legs):
    """Reserve the modeled cost of liquidating only the proposed increment."""
    return math.fsum(
        max(0.0, goal - held) * (1.0 - (1.0 - BASE_FRICTION) ** count)
        for goal, held, count in zip(target, current, legs, strict=True)
    )


def weekly_returns(equity):
    return [new / old - 1 for old, new in zip(equity, equity[1:])]


def diagnostics(equity, weekly_activity, benchmark):
    returns = weekly_returns(equity)
    passive = weekly_returns(benchmark)
    if not weekly_activity or len(returns) != len(weekly_activity) or len(returns) != len(passive):
        raise ValueError("Mismatched or missing weekly evidence")
    market_variance = variance(passive)
    beta = covariance(returns, passive) / market_variance if market_variance > 0 else None
    peak = equity[0]
    duration = max_duration = 0
    for ending in equity[1:]:
        if ending >= peak:
            peak = ending
            duration = 0
        else:
            duration += 1
            max_duration = max(duration, max_duration)
    return dict(
        turnover_chf=round(weekly_activity[-1]["turnover_chf"], 2),
        mean_close_gross_exposure_pct=round(100 * fmean(w["gross_exposure"] for w in weekly_activity), 3),
        max_close_gross_exposure_pct=round(100 * max(w["gross_exposure"] for w in weekly_activity), 3),
        worst_week_pct=round(100 * min(returns), 3),
        longest_underwater_weeks=max_duration,
        weekly_beta_to_passive=None if beta is None else round(beta, 4),
    )


def compare(tape, times, bps):
    results, paths, observations = {}, {}, {}
    for name in ("passive", "exact", "exit_reserve"):
        observations[name] = []
        results[name], paths[name] = ledger.run_portfolio(
            tape, times, None, "passive" if name == "passive" else "exact", bps / 10_000,
            extra_penalty=exit_reserve if name == "exit_reserve" else None,
            weekly_activity=observations[name],
        )
    for name, result in results.items():
        result.update(diagnostics(paths[name], observations[name], paths["passive"]))
        fee_fraction = source.FEE_RATE / (bps / 10_000)
        fees = result["friction_chf"] * fee_fraction
        result["modeled_commission_chf"] = round(fees, 2)
        result["modeled_spread_slippage_chf"] = round(result["friction_chf"] - fees, 2)
    candidate, incumbent = results["exit_reserve"], results["exact"]
    pnl_delta = candidate["pnl_chf"] - incumbent["pnl_chf"]
    savings = incumbent["friction_chf"] - candidate["friction_chf"]
    saved_fees = savings * source.FEE_RATE / (bps / 10_000)
    return dict(
        policies=results,
        paired_relative_growth=ledger.bootstrap(paths["exit_reserve"], paths["exact"]),
        incremental_pnl_chf=round(pnl_delta, 2),
        incremental_at_observed_quantities_chf=dict(
            before_friction=round(pnl_delta - savings, 2),
            saved_modeled_commission=round(saved_fees, 2),
            saved_modeled_spread_slippage=round(savings - saved_fees, 2),
        ),
    )


def study():
    archives = [source.ARCHIVE, ledger.ARCHIVE]
    base, alternate = [json.loads(gzip.decompress(path.read_bytes())) for path in archives]
    series, _ = source.load_prices(base)
    kraken = ([series[name] for name in source.PAIRS[:3]], series["USDCHF"], LEGS)
    binance = ledger.public_tape(alternate)
    times = ledger.period(binance)
    if not set(times).issubset(ledger.period(kraken)):
        raise ValueError("Venues require identical evaluation weeks")
    return dict(
        protocol_sha256=hashlib.sha256(PROTOCOL.read_text("utf-8").encode()).hexdigest(),
        inputs_sha256={path.name: hashlib.sha256(source.encode(blob)).hexdigest()
                       for path, blob in zip(archives, (base, alternate), strict=True)},
        first_decision=source.utc(times[0]),
        liquidation=source.utc(times[-1] + ledger.WEEK),
        weeks=len(times),
        capital_chf=source.CAPITAL,
        cash_pnl_chf=0,
        venues={name: {str(bps): compare(tape, times, bps) for bps in (60, 100)}
                for name, tape in (("kraken", kraken), ("binance", binance))},
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    report = json.dumps(study(), indent=2, allow_nan=False, sort_keys=True) + "\n"
    if args.output is None:
        print(report, end="")
    else:
        args.output.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
