"""Compara una contracción de covarianza prerregistrada con la política exacta."""

import argparse
import gzip
import hashlib
import json
import math
from pathlib import Path
from statistics import median

from market_replay import diversified_robustness as ledger
from market_replay import diversified_study as source
from market_replay.exit_cost_reserve import diagnostics, weekly_returns
from strategies.diversified import ASSETS, LEGS, WINDOW

PROTOCOL = source.ROOT / "docs/COVARIANZA_PROTOCOLO.md"


def estimate(observations):
    """Ledoit–Wolf hacia traza/p. Ambas matrices de salida tienen divisor n−1."""
    n = len(observations)
    if n < 2 or not observations[0]:
        raise ValueError("Se requieren al menos dos observaciones no vacías.")
    p = len(observations[0])
    if any(len(row) != p or not all(math.isfinite(x) for x in row) for row in observations):
        raise ValueError("Las observaciones deben ser finitas y de igual dimensión.")
    means = [math.fsum(col) / n for col in zip(*observations)]
    x = [[v - m for v, m in zip(row, means)] for row in observations]
    sample = [[math.fsum(row[i] * row[j] for row in x) / n for j in range(p)] for i in range(p)]
    mu = math.fsum(sample[i][i] for i in range(p)) / p
    target = [[mu if i == j else 0.0 for j in range(p)] for i in range(p)]
    distance = math.fsum((sample[i][j] - target[i][j]) ** 2 for i in range(p) for j in range(p))
    dispersion = math.fsum((row[i] * row[j] - sample[i][j]) ** 2
                           for row in x for i in range(p) for j in range(p)) / n**2
    alpha = min(1.0, dispersion / distance) if distance else 0.0
    factor = n / (n - 1)
    shrunk = [[factor * ((1 - alpha) * sample[i][j] + alpha * target[i][j])
               for j in range(p)] for i in range(p)]
    return [[factor * s for s in row] for row in sample], shrunk, alpha


def risk_deltas(history, states):
    observations = []
    for asset in ASSETS:
        prices = history[asset][-WINDOW:]
        if len(prices) != WINDOW or any(p <= 0 or not math.isfinite(p) for p in prices):
            raise ValueError("Se requieren 40 cierres positivos y finitos por activo.")
        observations.append([math.log(b / a) for a, b in zip(prices, prices[1:])])
    sample, shrunk, alpha = estimate(list(zip(*observations)))
    changes = [
        6 * math.fsum(w[i] * w[j] * (shrunk[i][j] - sample[i][j])
                      for i in range(len(ASSETS)) for j in range(len(ASSETS)))
        for w in states
    ]
    return changes, alpha


def compare(tape, times, bps):
    paths, policies, traces, alphas = {}, {}, {}, []

    def adjust(history, states):
        changes, alpha = risk_deltas(history, states)
        alphas.append(alpha)
        return changes

    for name in ("passive", "exact", "ledoit_wolf"):
        activity, traces[name] = [], {}
        policies[name], paths[name] = ledger.run_portfolio(
            tape, times, None, "passive" if name == "passive" else "exact", bps / 10_000,
            risk_adjustment=adjust if name == "ledoit_wolf" else None,
            decision_log=traces[name], weekly_activity=activity,
        )
        policies[name].update(diagnostics(paths[name], activity, paths["passive"]))
        policies[name]["losing_weeks"] = sum(r < 0 for r in weekly_returns(paths[name]))
    if traces["exact"].keys() != traces["ledoit_wolf"].keys():
        raise ValueError("Las fechas de decisión de las dos ramas difieren.")
    actionable = [t for t in traces["exact"] if t + ledger.WEEK <= times[-1]]
    changes = [
        {"decision": source.utc(t), "exact": traces["exact"][t], "ledoit_wolf": traces["ledoit_wolf"][t]}
        for t in actionable if traces["exact"][t] != traces["ledoit_wolf"][t]
    ]
    baseline, candidate = policies["exact"], policies["ledoit_wolf"]
    return {
        "policies": policies, "cash_pnl_chf": 0.0,
        "gain_vs_exact_chf": round(candidate["pnl_chf"] - baseline["pnl_chf"], 2),
        "turnover_vs_exact_chf": round(candidate["turnover_chf"] - baseline["turnover_chf"], 2),
        "paired_relative_growth": ledger.bootstrap(paths["ledoit_wolf"], paths["exact"], comparisons=2),
        "decisions_with_later_execution_window": len(actionable),
        "unexecuted_terminal_plans": len(traces["exact"]) - len(actionable),
        "unchanged_decisions": len(actionable) - len(changes), "changed_decisions": changes,
        "shrinkage_min_median_max": [min(alphas), median(alphas), max(alphas)],
    }


def study():
    archives = (source.ARCHIVE, ledger.ARCHIVE)
    kraken_blob, binance_blob = [json.loads(gzip.decompress(p.read_bytes())) for p in archives]
    series, _ = source.load_prices(kraken_blob)
    kraken = ([series[name] for name in source.PAIRS[:3]], series["USDCHF"], LEGS)
    binance = ledger.public_tape(binance_blob)
    times = ledger.period(binance)
    if len(times) != 285 or not set(times).issubset(ledger.period(kraken)):
        raise ValueError("La muestra no coincide con las 285 semanas comunes registradas.")
    return {
        "protocol_sha256": hashlib.sha256(PROTOCOL.read_text("utf-8").encode()).hexdigest(),
        "inputs_sha256": {path.name: hashlib.sha256(source.encode(blob)).hexdigest()
                          for path, blob in zip(archives, (kraken_blob, binance_blob))},
        "first_decision": source.utc(times[0]), "liquidation": source.utc(times[-1] + ledger.WEEK),
        "weeks": len(times), "capital_chf": source.CAPITAL, "selection_candidates": 1,
        "venues": {name: {str(bps): compare(tape, times, bps) for bps in (60, 100)}
                   for name, tape in (("kraken", kraken), ("binance", binance))},
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path)
    output = cli.parse_args().output
    report = json.dumps(study(), indent=2, allow_nan=False, sort_keys=True) + "\n"
    if output:
        output.write_text(report, encoding="utf-8")
    else:
        print(report, end="")


if __name__ == "__main__":
    main()
