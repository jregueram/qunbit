"""Ensayo del motor real sobre una cuenta paper temporal sin clientes conectados."""

import argparse
from collections import Counter
import json
from pathlib import Path
import tempfile
import time

from agents.registry import Registry
from paper_trading.v2_engine import Engine


def run():
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp)
        roles = Registry(path / "agents.sqlite3")
        roles.enable_public_sources()
        engine = Engine(path, roles, interval=2)
        engine.start()
        try:
            until = time.monotonic() + 70
            while time.monotonic() < until:
                rows = roles.list()
                if all(
                    r["runs"] >= 2 and r["status"] == "funcional" for r in rows
                ) and roles.source_cache.records.keys() >= {"news", "financial", "fx"}:
                    break
                time.sleep(0.15)
            state = engine.state()
            rows = roles.list()
            result = {
                "purpose": "ensayo paper temporal sin sesiones de cliente",
                "asof": state["asof"],
                "feed": state["source"],
                "cycles": state["cycle"],
                "fills": state["fill_count"],
                "updated_public_inputs": sorted(roles.source_cache.records),
                "statuses": dict(Counter(r["status"] for r in rows)),
                "roles": [
                    {
                        k: r[k]
                        for k in (
                            "id",
                            "name",
                            "last_cycle",
                            "runs",
                            "last_at",
                            "last_result",
                        )
                    }
                    for r in rows
                ],
            }
            if not all(r["runs"] >= 2 and r["status"] == "funcional" for r in rows):
                raise RuntimeError(result["statuses"])
            return result
        finally:
            engine.close()
            roles.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    evidence = run()
    if args.out:
        args.out.write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(
        json.dumps(
            {k: v for k, v in evidence.items() if k != "roles"}, ensure_ascii=True
        )
    )
