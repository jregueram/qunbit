"""Synthetic hybrid proposal -> PAPER orders -> later fills -> ledger restart.

Run ``python -m examples.hybrid_paper --output results/hybrid-paper-01``.
The output directory must be new. No external market or broker is contacted.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from qunbit_extension.adaptive_control import make_algorithm_broker
from qunbit_extension.contracts import CostModel, Instrument, Quote
from qunbit_extension.controller import AlgorithmPaperController
from qunbit_extension.hybrid import HybridConfig, HybridInvestmentAlgorithm


def run_demo(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=False)
    path = output / "hybrid-paper.sqlite"
    clock = pd.Timestamp("2024-06-01T10:00:00Z")
    t = np.arange(-159, 1)
    prices = pd.DataFrame({"SYNTH_A": 10 * np.exp(.003 * t),
                           "SYNTH_B": 20 * np.exp(-.001 * t)},
                          index=pd.date_range(end=clock, periods=160, freq="D"))
    costs = CostModel(commission_bps=2, minimum_commission=.01, slippage_bps=1)
    algorithm = HybridInvestmentAlgorithm(HybridConfig(
        training_window=120, quantum_enabled=True, n_qubits=2,
        original_features_enabled=True,
    ))
    with make_algorithm_broker(path, costs=costs) as broker:
        controller = AlgorithmPaperController(broker, [Instrument(s) for s in prices], algorithm)
        for symbol in prices:
            p = float(prices[symbol].iloc[-1])
            controller.observe(Quote(symbol, clock.isoformat(), p, p, 1000, 1000, source="synthetic"))
        decision = controller.rebalance(prices, decision_id="synthetic-hybrid-1")
        fills_before_later_quotes = len(broker.fills())
        fills = []
        for symbol in prices:
            p = float(prices[symbol].iloc[-1])
            fills.extend(controller.observe(Quote(symbol, (clock + pd.Timedelta(minutes=1)).isoformat(),
                                                  p, p, 1000, 1000, source="synthetic")))
        before_restart = broker.snapshot()
        audit = broker.ledger.verify()
    with make_algorithm_broker(path, costs=costs) as restarted:
        after_restart = restarted.snapshot()
        preserved = (after_restart["cash"] == before_restart["cash"]
                     and after_restart["positions"] == before_restart["positions"]
                     and restarted.fills() == fills)
    result = {
        "evaluation": "synthetic_software_test", "live_trading": False,
        "physical_qpu": False, "profitability_proven": False,
        "proposal": decision["proposal"], "decision_status": decision["status"],
        "submitted_order_count": len(decision["orders"]),
        "fills_before_later_quotes": fills_before_later_quotes,
        "later_fills": fills, "ledger_preserved_after_restart": preserved,
        "audit": audit, "final_account": after_restart,
    }
    (output / "hybrid-paper.json").write_text(json.dumps(result, indent=2, ensure_ascii=False,
                                                        allow_nan=False), encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/hybrid-paper-01"))
    args = parser.parse_args()
    report = run_demo(args.output)
    print(json.dumps({key: report[key] for key in (
        "evaluation", "submitted_order_count", "fills_before_later_quotes",
        "ledger_preserved_after_restart", "audit", "live_trading", "physical_qpu",
    )}, indent=2, allow_nan=False))
