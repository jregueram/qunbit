"""Compare the archived scanner history with the maximum horizon in the paper engine."""

import argparse
import gzip
import hashlib
import json
from collections import Counter
from unittest.mock import patch

from market_replay import entry_fee_quarters as quarters


def scanner_path(times, rows, cost, length):
    observed_windows = Counter()
    scan = quarters.scanner.scan

    def observe(*args, **kwargs):
        found = scan(*args, **kwargs)
        if found["selected"]:
            observed_windows[found["selected"]["window"]] += 1
        return found

    with patch.object(quarters.scanner, "scan", observe):
        report, tape = quarters.run_rule(times, rows, True, cost, return_tape=True,
                                         previous_closes=length)
    decisions = {(t, asset): (side, quantity) if quantity is not None else None
                 for t, asset, side, _, quantity in tape["decisions"]}
    if len(decisions) != len(tape["decisions"]):
        raise ValueError("Duplicate market decision for a candle")
    metrics = quarters.metrics(report)
    metrics["selected_by_window"] = dict(sorted(observed_windows.items()))
    metrics["evaluated_configurations"] = report["research_counts"]["candidate_configurations"]
    return metrics, decisions


def study():
    raw = quarters.src.ARCHIVE.read_bytes()
    archive = json.loads(gzip.decompress(raw))
    cost = quarters.harness.SCENARIOS["sensitivity_80bp"]
    reference = json.loads(quarters.REPORT.read_bytes())
    weeks = {}
    for start in quarters.src.STARTS:
        day = quarters.stamp(start)
        times, rows, _ = quarters.align(archive["windows"][str(start)], start)
        baseline, first = scanner_path(times, rows, cost, 31)
        full, second = scanner_path(times, rows, cost, 32)
        published = reference["weeks"][day]["scenarios"]["sensitivity_80bp"]
        if baseline["fill_trace_sha256"] != published["reserved"]["fill_trace_sha256"]:
            raise ValueError(f"{day}: historical baseline mismatch")
        if first.keys() != second.keys():
            raise ValueError("The number of observable asset-times changed")
        changes = sum(first[key] != second[key] for key in first)
        weeks[day] = {"archived_31": baseline, "engine_32": full,
                      "observed_decisions": len(first), "changed_selected_orders": changes,
                      "cash_net_usd": 0, "passive_net_usd": published["passive"]["liquidation_net_pl_usd"]}
    protocol = quarters.src.ROOT / "docs/VENTANA_32_PROTOCOLO.md"
    return {"protocol_sha256": hashlib.sha256(protocol.read_bytes()).hexdigest(),
            "archive_sha256": hashlib.sha256(raw).hexdigest(), "weeks": weeks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    result = study()
    output = quarters.src.ROOT / "docs/VENTANA_32_RESULTADOS.json"
    serialized = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.verify:
        if json.loads(output.read_bytes()) != json.loads(serialized):
            raise SystemExit("La réplica de paridad histórica difiere del resultado archivado")
    else:
        output.write_text(serialized, encoding="utf-8")
    for week, fields in result["weeks"].items():
        print(week, fields["changed_selected_orders"], fields["engine_32"]["liquidation_net_pl_usd"])
