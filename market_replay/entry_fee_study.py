"""Replay a screening-only fee reserve on frozen, public single-leg Kraken/USD bars."""

import json
from collections import Counter
from pathlib import Path
from statistics import median
from unittest.mock import patch

from market_replay import cost_guard_study as harness
from paper_trading.entry_fees import AS_OF, entry_reserve
from paper_trading.v2_market import stamp
from paper_trading.v2_opportunities import scan

ROOT = Path(__file__).resolve().parents[1]


def study(frozen):
    times, rows = harness.align(harness.unpack(frozen))
    start = len(times) // 3
    half = (start + len(times)) // 2
    folds = {
        "all": (start, len(times)),
        "first": (start, half),
        "second": (half, len(times)),
    }
    result = {}
    indices = {t: i for i, t in enumerate(times)}
    for label, (a, b) in folds.items():
        result[label] = {}
        for enabled in (False, True):
            counts = Counter()
            omitted = []

            def screen(asset, history, book, **kwargs):
                old = scan(asset, history, book, **kwargs, confirm_signal_cost=True)
                if not enabled or kwargs["signal"] != "buy":
                    return old
                reserve = entry_reserve(
                    {"venue": "kraken", "base": asset, "quote": "USD"}, settlement="USD"
                )
                new = scan(
                    asset,
                    history,
                    book,
                    **kwargs,
                    confirm_signal_cost=True,
                    cost_reserve=reserve,
                )
                if old["selected"]:
                    counts["otherwise_selected_buys"] += 1
                    counts["still_selected" if new["selected"] else "blocked"] += 1
                    if not new["selected"]:
                        omitted.append((asset, kwargs["now"]))
                return new

            with patch.object(harness, "scan", screen):
                report, _ = harness.simulate(
                    times, rows, a, b, "guard", harness.SCENARIOS["paper_10bp"]
                )
            result[label]["reserve" if enabled else "legacy"] = {
                k: report[k]
                for k in (
                    "liquidation_net_pl_usd",
                    "fees_paid_usd",
                    "buys",
                    "sells",
                    "turnover_usd",
                    "fill_trace_sha256",
                )
            }
            if enabled:
                result[label]["same_state_buy_proposals"] = dict(counts)
                # Ex-post opportunity diagnostic. Prices never enter the screen.
                returns = []
                for asset, next_open in omitted:
                    i = indices.get(next_open)
                    if i is not None and i + 2 < b:
                        pair = rows[asset]
                        returns.append(
                            10000 * (float(pair[i + 2][4]) / float(pair[i][1]) - 1)
                        )
                result[label]["missed_15min_gross_bps"] = dict(
                    observed=len(returns),
                    higher=sum(r > 0 for r in returns),
                    lower=sum(r < 0 for r in returns),
                    flat=sum(r == 0 for r in returns),
                    median_bps=round(median(returns), 3) if returns else None,
                )
    return dict(
        first_open=stamp(times[start]),
        end=stamp(times[-1] + 300),
        markets=list(harness.PRODUCTS),
        public_input_sha256=frozen["sha256"],
        fee_schedule_asof=AS_OF,
        base_currency="USD",
        charged_paper_bps_per_side=10,
        screening_reserve_bps_per_side=80,
        bars_per_market=len(times) - start,
        results=result,
    )


if __name__ == "__main__":
    inputs = json.loads((ROOT / "docs/COST_GUARD_STUDY.json").read_bytes())[
        "public_inputs"
    ]
    result = study(inputs)
    (ROOT / "docs/ENTRY_FEE_STUDY.json").write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", "utf8"
    )
    print(json.dumps(result["results"], indent=1))
