"""Frozen dependency graph and admission budget for native paper observations."""
import ast
from functools import lru_cache
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAMILY = "usd-paired-01"
MARKETS = 12
ATTEMPTS = 2
# One terminal look per trial. Both methods vs each other and cash, normal and stressed.
TESTS = 2 * 2 * 2
ALPHA = .05 / (MARKETS * ATTEMPTS * TESTS)
MAX_LAG = 60
COMPONENTS = {
    "prediction": (
        "extensions/hybrid/forecast_worker.py", "extensions/hybrid/qunbit_extension/hybrid.py",
        "extensions/hybrid/qunbit_extension/quantum.py", "extensions/hybrid/qunbit_extension/original_bridge.py",
        "extensions/hybrid/qunbit_extension/portfolio.py", "extensions/hybrid/qunbit_extension/adaptive_control.py",
        "extensions/hybrid/qunbit_extension/risk.py", "extensions/hybrid/requirements.lock",
        "learning/external_challenger.py",
        ("learning/production_routes.py", ("learn", "calibration")),
        ("paper_trading/hybrid_allocation.py", ("_live_weight",))),
    "costs": (("paper_trading/native_valuation.py", ("COST_VERSION", "require", "charge", "amounts",
               "check_lot","from_notional","top_terms","usage_for","consume_levels","price_levels",
               "round_trip","capture_inputs")), "paper_trading/native_valuation_study.py",
              "paper_trading/native_currency.py", "paper_trading/entry_fees.py",
              ("paper_trading/native_signal_pipeline.py", ("policy_for",)),
              ("paper_trading/forward_capture.py", ("_native_outcomes", "_outcomes"))),
    "execution": ("paper_trading/usd139.py", "paper_trading/native_execution_depth.py",
                  "paper_trading/native_epoch_execution.py",
                  "paper_trading/native_l2_depth88.py",
                  ("paper_trading/native_signal_scan.py", ("remaining_entry_return", "NativeScanTerms.__init__",
                      "NativeScanTerms._settle", "NativeScanTerms._empty", "NativeScanTerms._exitable_lots",
                      "NativeScanTerms.plan", "NativeScanTerms._price_lots", "full_exit_screen", "bearish_profit_bars"))),
    "comparison": (("paper_trading/model_arbiter.py", ("compare", "metrics", "sign_p", "METHODS",
                                                       "COSTS", "ALPHA", "MIN_BLOCKS")),),
}


def identity(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def source_digest(path, names=None):
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if names:
        nodes = {}
        for item in ast.parse(raw).body:
            if isinstance(item, ast.FunctionDef):
                nodes[item.name] = item
            if isinstance(item, ast.ClassDef):
                for function in item.body:
                    if isinstance(function, ast.FunctionDef):
                        nodes[item.name+"."+function.name] = function
            if isinstance(item, ast.Assign) and isinstance(item.targets[0], ast.Name):
                nodes[item.targets[0].id] = item
        raw = "\n".join(ast.dump(nodes[n], include_attributes=False) for n in names).encode()
    return hashlib.sha256(raw).hexdigest()


@lru_cache(maxsize=1)
def components():
    out = {}
    for kind, files in COMPONENTS.items():
        items = {}
        for spec in files:
            path, names = spec if isinstance(spec, tuple) else (spec, None)
            items[path] = source_digest(ROOT / path, names)
        out[kind] = identity(items)
    # Deliberately omit queueing, reporting, retry timers, host capacity and UI.
    out["sampling"] = identity(dict(protocol=FAMILY, currency="USD", max_lag=MAX_LAG,
                                    markets=MARKETS, attempts=ATTEMPTS, tests=TESTS,
                                    base_capital="100", blocks=12, step=300))
    return out


def register_family(db, symbol, period, previous):
    """Only the first 12 distinct markets and two attempts per market can qualify.

    This allocation is serialized by ForwardLedger.register's BEGIN IMMEDIATE.
    Expiry, version changes and failed protocols cannot refund a spent attempt.
    Extra registrations retain descriptive value, never a fresh test budget.
    """
    counts = dict(db.execute("""SELECT symbol,count(*) FROM trials
        WHERE json_extract(payload,'$.family.id')=? GROUP BY symbol ORDER BY min(rowid)""", (FAMILY,)))
    ordinal = list(counts).index(symbol)+1 if symbol in counts else len(counts)+1
    attempt = counts.get(symbol, 0)+1
    return dict(id=FAMILY, market_number=ordinal, attempt=attempt, predecessor=previous,
                alpha=ALPHA, terminal_tests=TESTS, markets=MARKETS, max_attempts=ATTEMPTS,
                eligible=ordinal<=MARKETS and attempt<=ATTEMPTS and period==300)
