"""Content identity of the production modules used by the extended-market comparison."""

import hashlib
from functools import lru_cache
from pathlib import Path


FILES = (
    "agents/analysts.py", "agents/committee.py", "agents/quantum_allocation.py", "agents/registry.py",
    "backend/markets.py", "backend/market_sources.py", "strategies/diversified.py",
    "engines/quantum/decision_quality.py", "engines/quantum/physical.py",
    "engines/quantum/provider_live.py", "engines/quantum/paper_limits.py",
    "engines/quantum/belenos_decision.py", "engines/quantum/belenos_live.py",
    "paper_trading/diversified_forward.py", "paper_trading/entry_calibration.py", "paper_trading/entry_fees.py",
    "paper_trading/market_orders.py", "paper_trading/portfolio_risk.py",
    "paper_trading/qpu_forward.py", "paper_trading/universe_strategy.py",
    "paper_trading/v2_engine.py", "paper_trading/v2_opportunities.py",
    "paper_trading/v2_liquidity.py", "paper_trading/v2_market.py",
    "paper_trading/v2_risk.py", "paper_trading/v2_sizing.py", "paper_trading/weekly_budget.py",
)


@lru_cache(maxsize=1)
def source_digest():
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    try:
        for name in FILES:
            data = (root / name).read_bytes().replace(b"\r\n", b"\n")
            digest.update(name.encode("ascii") + b"\0" + hashlib.sha256(data).digest())
    except OSError:
        return None
    return digest.hexdigest()
