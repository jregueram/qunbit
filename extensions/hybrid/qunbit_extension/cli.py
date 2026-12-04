"""Reproducible local commands for the independent extension."""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import sys


def write_json(path: Path, value):
    from .backtesting import json_safe
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(json_safe(value), ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def doctor() -> dict:
    from . import __version__
    from .models import optional_backends
    from .providers import provider_status
    from .original_bridge import original_manifest
    return {"extension_version": __version__, "python": platform.python_version(), "platform": platform.platform(),
            "cpu_count_reported": os.cpu_count(), "environment": "current execution host; not verified user PC",
            "packages": {name: importlib.metadata.version(name) for name in ("numpy", "scipy", "pandas", "scikit-learn")},
            "optional_ml": optional_backends(), "providers": provider_status(),
            "original_qunbit_source_available": original_manifest().get("source_available", False), "physical_qpu_tested": False, "live_trading": False}


def learning_demo(frame, output: Path) -> dict:
    import numpy as np
    from .models import DelayedOnlineSGD
    close = frame.close
    changes = close.pct_change()
    features = np.column_stack((changes.to_numpy(), changes.rolling(10).mean().to_numpy(), changes.rolling(10).std().to_numpy()))
    model = DelayedOnlineSGD(["return_1", "mean_10", "volatility_10"], random_state=7)
    baseline = None
    predictions = []
    pending = None
    baseline_correct = learned_correct = comparisons = 0
    coef_before = None
    for i in range(20, len(frame) - 1):
        now = frame.index[i]
        if pending is not None:
            label = int(close.iloc[i] > close.iloc[i - 1])
            model.provide_label(pending, label, now)
            model.mature(now)
        if i == 80:
            model.save(output / "frozen_baseline.json")
            baseline = DelayedOnlineSGD.load(output / "frozen_baseline.json")
            coef_before = baseline.estimator.coef_.copy()
        pred = model.predict_and_queue(f"event-{i}", features[i], now, frame.index[i + 1])
        pending = f"event-{i}"
        if baseline is not None:
            frozen_prediction = int(baseline.estimator.predict(baseline.scaler.transform(features[i].reshape(1, -1)))[0])
            # Outcome is used only for the report. Training waits until next loop time.
            actual = int(close.iloc[i + 1] > close.iloc[i])
            learned_correct += int(pred["prediction"] == actual)
            baseline_correct += int(frozen_prediction == actual)
            comparisons += 1
            predictions.append({"at": now.isoformat(), "prediction": pred["prediction"], "frozen_prediction": frozen_prediction, "label_matures_at": frame.index[i + 1].isoformat(), "realized_label": actual})
    if pending:
        last = frame.index[-1]
        model.provide_label(pending, int(close.iloc[-1] > close.iloc[-2]), last)
        model.mature(last)
    model.save(output / "online_model.json")
    restored = DelayedOnlineSGD.load(output / "online_model.json")
    result = {"evaluation": "synthetic_test", "metrics": model.metrics(), "comparison_samples": comparisons,
              "online_accuracy_comparison_window": learned_correct / comparisons if comparisons else None,
              "frozen_baseline_accuracy_same_window": baseline_correct / comparisons if comparisons else None,
              "weights_changed": bool(coef_before is not None and not np.allclose(coef_before, model.estimator.coef_)),
              "restart_weights_identical": bool(np.array_equal(restored.estimator.coef_, model.estimator.coef_)),
              "predictions": predictions, "profitability_proven": False}
    write_json(output / "learning.json", result)
    return {k: v for k, v in result.items() if k != "predictions"}


def demo(output: Path, seed: int = 7) -> dict:
    import numpy as np
    from .backtesting import backtest_bars
    from .data import synthetic_ohlcv
    from .integration import QunbitExtension
    from .persistence import Ledger
    output.mkdir(parents=True, exist_ok=True)
    if (output / "paper.sqlite").exists():
        raise ValueError("Demo output already contains a ledger; choose a new output directory")
    frame = synthetic_ohlcv(360, seed=seed)
    frame.to_csv(output / "synthetic_ohlcv.csv", index_label="timestamp")
    reports = {}
    for cash in (100.0, 10000.0):
        account = f"paper_{int(cash)}"
        report = backtest_bars(frame, initial_cash=cash, ledger_path=output / "paper.sqlite", account_id=account,
                               data_kind="synthetic", source="seeded synthetic demo", strategy="trend")
        write_json(output / f"{account}.json", report)
        reports[account] = {"initial_cash": cash, "final_equity": report["final_equity"], "metrics": report["metrics"], "fill_count": report["fill_count"], "audit": report["audit"]}
    rng = np.random.default_rng(seed)
    matrix = rng.normal(0.0001, 0.01, (180, 5))
    allocation = QunbitExtension().allocate(matrix, method="cvar", bounds=(0, 0.4))
    write_json(output / "allocation.json", allocation)
    learning = learning_demo(frame, output)
    from .quantum import solve_qubo
    from .portfolio import portfolio_qubo
    q, offset = portfolio_qubo(matrix.mean(axis=0), np.cov(matrix, rowvar=False), 2, risk_aversion=5)
    tournament = {}
    for method in ("exact", "qaoa", "vqe", "annealing", "quantum_annealing"):
        tournament[method] = solve_qubo(q, method=method)
    write_json(output / "quantum_comparison.json", {"qubo": q, "offset": offset, "methods": tournament,
                "backend": "local_classical_simulation_of_quantum_methods", "physical_qpu": False,
                "quality_comparison": "same Q matrix, penalties and exact baseline", "profitability_proven": False})
    backup = Ledger(output / "paper.sqlite").backup(output / "paper_backup.sqlite")
    summary = {"data_kind": "synthetic", "seed": seed, "paper_accounts": reports, "learning": learning,
               "allocation": allocation, "quantum_methods": list(tournament), "backup_verified": backup["valid"],
               "live_trading": False, "profitability_proven": False, "original_qunbit_integration_verified": False}
    write_json(output / "summary.json", summary)
    write_json(output / "environment.json", doctor())
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(prog="qunbit-extension", description="Qunbit independent research and paper extension")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Show actual runtime and optional dependency availability")
    sub.add_parser("capabilities", help="Show feature-by-feature implementation status")
    original = sub.add_parser("original", help="Run one reviewed original Qunbit analytical operation")
    from .original_bridge import OPERATIONS
    original.add_argument("operation", choices=OPERATIONS)
    original.add_argument("--input", type=Path, required=True)
    original.add_argument("--output", type=Path)
    d = sub.add_parser("demo", help="Run synthetic paper, learning and quantum comparison demos")
    d.add_argument("--output", type=Path, default=Path("results/demo"))
    d.add_argument("--seed", type=int, default=7)
    b = sub.add_parser("backtest", help="Run bar backtest against your supplied licensed CSV")
    b.add_argument("csv", type=Path)
    b.add_argument("--source", required=True)
    b.add_argument("--data-kind", required=True, choices=("historical", "synthetic", "delayed"))
    b.add_argument("--strategy", choices=("trend", "mean_reversion", "momentum"), default="trend")
    b.add_argument("--cash", type=float, default=100.0)
    b.add_argument("--periods-per-year", type=int, default=252)
    b.add_argument("--output", type=Path, default=Path("results/backtest.json"))
    server = sub.add_parser("serve", help="Start authenticated loopback analytical API")
    server.add_argument("--port", type=int, default=8877)
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            result = doctor()
        elif args.command == "capabilities":
            from .catalog import capabilities
            result = capabilities()
        elif args.command == "original":
            from .original_bridge import OriginalQunbitBridge
            payload = json.loads(args.input.read_text(encoding="utf-8"))
            result = OriginalQunbitBridge().call(args.operation, payload)
            if args.output:
                write_json(args.output, result)
        elif args.command == "demo":
            result = demo(args.output, args.seed)
        elif args.command == "backtest":
            from .backtesting import backtest_bars
            from .data import read_ohlcv
            frame = read_ohlcv(args.csv)
            report = backtest_bars(frame, strategy=args.strategy, initial_cash=args.cash, data_kind=args.data_kind,
                                   source=args.source, periods_per_year=args.periods_per_year)
            write_json(args.output, report)
            result = {"file": str(args.output.resolve()), "metrics": report["metrics"], "evaluation": report["evaluation"]}
        elif args.command == "serve":
            import uvicorn
            from .api import create_app
            uvicorn.run(create_app(), host="127.0.0.1", port=args.port, limit_concurrency=2)
            return 0
        from .backtesting import json_safe
        print(json.dumps(json_safe(result), ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (ValueError, RuntimeError, ImportError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

