"""Compara el filtro de momentum y coste en datos públicos congelados y cartera de ensayo."""

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from market_replay import cost_guard_study as harness
from paper_trading.v2_market import stamp
from paper_trading.v2_opportunities import scan


def study(blob):
    data = harness.unpack(blob)
    times, rows = harness.align(data)
    split = len(times) // 3
    half = (split + len(times)) // 2
    results = {}
    for model in ("paper_10bp", "sensitivity_40bp"):
        comparison = {}
        for enabled in (False, True):

            def screen(asset, history, book, *, confirm=enabled, **kwargs):
                return scan(asset, history, book, **kwargs, confirm_signal_cost=confirm)

            runs = {}
            timelines = {}
            for fold, start, end in (
                ("conjunto", split, len(times)),
                ("primero", split, half),
                ("segundo", half, len(times)),
            ):
                with patch.object(harness, "scan", screen):
                    out, tape = harness.simulate(
                        times[:end],
                        {k: v[:end] for k, v in rows.items()},
                        start,
                        end,
                        "guard",
                        harness.SCENARIOS[model],
                    )
                fields = (
                    "liquidation_net_pl_usd",
                    "fees_paid_usd",
                    "buys",
                    "sells",
                    "max_marked_drawdown_pct",
                    "fill_trace_sha256",
                )
                runs[fold] = {k: out[k] for k in fields if k in out}
                if not any("liquidation" in k for k in runs[fold]):
                    raise ValueError(f"El harness cambió los campos: {sorted(out)}")
                timelines[fold] = tape
            for phase in ("fills", "decisions"):
                boundary = times[half]
                assert timelines["primero"][phase] == [
                    x for x in timelines["conjunto"][phase]
                    if (x[0] <= boundary if phase == "decisions" else x[0] < boundary)
                ]
            comparison["confirmacion_costes" if enabled else "filtro_anterior"] = runs
        results[model] = comparison
    return {
        "desde": stamp(times[split]),
        "hasta": stamp(times[-1] + 300),
        "sha256_entrada_publica": blob["sha256"],
        "productos": list(harness.PRODUCTS),
        "velas_por_activo": len(times) - split,
        "efectivo_pl_usd": 0,
        "prueba_de_prefijo": True,
        "resultados": results,
        "metodo": "Seis pares USD públicos de Kraken ajenos a los tres incidentes. Precio observado al cierre respecto a 31 cierres previos; todas las decisiones se resuelven desde la siguiente apertura. Diferencial, impacto y profundidad son supuestos de escenario documentados en el estudio de costes. La cartera y los costes de esta prueba están en USD y tienen un solo tramo. La selección de la hipótesis se hizo tras examinar los incidentes. Los resultados no acreditan rentabilidad futura.",
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--inputs", type=Path, default=Path("docs/COST_GUARD_STUDY.json"))
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    payload = json.loads(args.inputs.read_text(encoding="utf-8"))
    args.output.write_text(
        json.dumps(
            study(payload.get("public_inputs", payload)), indent=2, ensure_ascii=False
        )
        + "\n",
        encoding="utf-8",
    )
