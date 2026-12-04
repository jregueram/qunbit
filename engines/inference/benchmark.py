"""Exercise the local generative path on six synthetic arithmetic fixtures."""

import json
from statistics import median
from time import perf_counter

from engines.inference.gguf_cli import MODEL
from engines.inference.router import classify


def main():
    cases = [
        [0.01, 0.02],
        [-0.01, -0.02],
        [0.0, 0.0],
        [0.01, -0.02],
        [-0.01, 0.02],
        [0.005, -0.005],
    ]
    records = []
    for returns in cases:
        expected = classify(returns)["regime"]
        start = perf_counter()
        actual = classify(returns, local_model=MODEL)
        if (
            actual["engine"] != "llama.cpp"
            and actual.get("reason") != "model_disagreement"
        ):
            raise RuntimeError("El perfil opcional de inferencia no está disponible")
        records.append(
            {
                "returns": returns,
                "expected": expected,
                "generated": actual.get("generated_regime", actual["regime"]),
                "used_engine": actual["engine"],
                "seconds": perf_counter() - start,
            }
        )
    print(
        json.dumps(
            {
                "cases": records,
                "accuracy": sum(r["expected"] == r["generated"] for r in records)
                / len(records),
                "median_seconds": median(r["seconds"] for r in records),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
