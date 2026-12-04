"""Reproduce the weekly allocation with fixed composition and the same dated gross targets."""

import argparse
import gzip
import hashlib
import json
from pathlib import Path
from statistics import fmean

from market_replay import diversified_robustness as ledger
from market_replay import diversified_study as source
from market_replay.exit_cost_reserve import diagnostics
from strategies.diversified import LEGS, LIMITS, WEEK

PROTOCOL = source.ROOT / "docs/COMPARACION_EXPOSICION_PROTOCOLO.md"


def fixed_mix(weights):
    share = sum(weights) / sum(LIMITS)
    if not 0 <= share <= 1:
        raise ValueError("Gross target outside the strategic budget")
    return tuple(cap * share for cap in LIMITS)


def compare(tape, times, bps):
    results, paths, observations = {}, {}, {}
    exact_targets = {}
    friction = bps / 10_000

    def replay(name, policy, *, schedule=None, decision_log=None):
        activity = []
        results[name], paths[name] = ledger.run_portfolio(
            tape, times, None, policy, friction, weekly_activity=activity,
            decision_log=decision_log, target_schedule=schedule,
        )
        observations[name] = activity

    replay("exact", "exact", decision_log=exact_targets)
    schedule = {at: fixed_mix(weights) for at, weights in exact_targets.items()}
    replay("matched_gross", "scheduled", schedule=schedule)
    replay("constant_gross", "scheduled", schedule=dict.fromkeys(schedule, LIMITS))
    replay("buy_hold", "passive")
    for name in paths:
        results[name].update(diagnostics(paths[name], observations[name], paths["buy_hold"]))

    def delta(name, reference):
        return round(results[name]["pnl_chf"] - results[reference]["pnl_chf"], 2)

    difference = [100 * abs(lhs["gross_exposure"] - rhs["gross_exposure"])
                  for lhs, rhs in zip(observations["exact"], observations["matched_gross"], strict=True)]
    decisions = [at for at in exact_targets if at + WEEK <= times[-1]]
    return {
        "policies": results,
        "executable_decisions": len(decisions),
        "max_target_gap_pp": round(max(100 * abs(sum(exact_targets[at]) - sum(schedule[at]))
                                       for at in decisions), 12),
        "mean_absolute_actual_gross_gap_pp": round(fmean(difference), 4),
        "max_absolute_actual_gross_gap_pp": round(max(difference), 4),
        "paired_relative_growth_exact_vs_matched": ledger.bootstrap(paths["exact"], paths["matched_gross"]),
        "net_attribution_chf": {
            "asset_selection_at_matched_gross_target": delta("exact", "matched_gross"),
            "variable_vs_constant_gross_target": delta("matched_gross", "constant_gross"),
            "rebalance_vs_buy_and_hold": delta("constant_gross", "buy_hold"),
            "total_exact_vs_buy_and_hold": delta("exact", "buy_hold"),
        },
    }


def study():
    archives = (source.ARCHIVE, ledger.ARCHIVE)
    base, alternate = [json.loads(gzip.decompress(path.read_bytes())) for path in archives]
    series, _ = source.load_prices(base)
    kraken = ([series[name] for name in source.PAIRS[:3]], series["USDCHF"], LEGS)
    binance = ledger.public_tape(alternate)
    times = ledger.period(binance)
    if not set(times).issubset(ledger.period(kraken)):
        raise ValueError("The study requires identical evaluation dates")
    return {
        "protocol_sha256": hashlib.sha256(PROTOCOL.read_text("utf-8").encode()).hexdigest(),
        "input_sha256": {path.name: hashlib.sha256(source.encode(blob)).hexdigest()
                         for path, blob in zip(archives, (base, alternate), strict=True)},
        "capital_chf": source.CAPITAL, "cash_pnl_chf": 0.0, "weeks": len(times),
        "first_decision": source.utc(times[0]), "liquidation": source.utc(times[-1] + WEEK),
        "venues": {name: {str(bps): compare(tape, times, bps) for bps in (60, 100)}
                   for name, tape in (("kraken", kraken), ("binance", binance))},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = json.dumps(study(), indent=2, allow_nan=False, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    else:
        print(result, end="")


if __name__ == "__main__":
    main()
