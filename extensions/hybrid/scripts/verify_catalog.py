"""Resolve catalogue references without invoking services or executing actions."""
from __future__ import annotations

import importlib
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    catalogue = json.loads((ROOT / "qunbit_extension/resources/capabilities.json").read_text())
    references = [ref for row in catalogue["capabilities"] for ref in row["implementation"]]
    failures = []
    with zipfile.ZipFile(ROOT / "qunbit_extension/resources/original_qunbit.zip") as archive:
        names = set(archive.namelist())
        for ref in sorted(set(references)):
            try:
                if ref.startswith("resources/"):
                    file_name, _, inner = ref.partition(":")
                    if not (ROOT / "qunbit_extension" / file_name).is_file():
                        raise ValueError("Resource missing")
                    if inner and not any(n == inner or n.startswith(inner.rstrip("/") + "/") for n in names):
                        raise ValueError("Original source path missing")
                else:
                    module, *parts = ref.split(".")
                    value = importlib.import_module("qunbit_extension." + module)
                    for part in parts:
                        value = getattr(value, part)
            except (ImportError, AttributeError, ValueError) as exc:
                failures.append({"reference": ref, "error": str(exc)})
    report = {"feature_count": catalogue["feature_count"],
              "reference_occurrences": len(references), "distinct_references": len(set(references)),
              "missing_references": failures, "valid": not failures,
              "scope": "References resolve; this does not execute or certify every capability"}
    (ROOT / "reports/catalog_validation.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
