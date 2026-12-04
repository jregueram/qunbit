"""Exporta el seguimiento privado del veto semanal sin abrir el motor ni consultar fuentes."""

import argparse
import json
import os
import time
from pathlib import Path

from paper_trading.weekly_veto_study import report


def main():
    cmd = argparse.ArgumentParser(description=__doc__)
    cmd.add_argument(
        "--data",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data/qunbit-v02",
    )
    args = cmd.parse_args()
    result = report(args.data / "universe-strategy.sqlite3", time.time())
    directory = args.data / "contraste-veto-semanal"
    directory.mkdir(exist_ok=True)
    target = directory / "ULTIMO.json"
    temp = directory / f".{os.getpid()}.tmp"
    temp.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temp, target)
    print(
        result["estado"],
        result["candidatas_observadas"],
        "señales técnicas bajo veto,",
        result["parejas_maduras"],
        "pares con resultado.",
    )
    print(target)


if __name__ == "__main__":
    main()
