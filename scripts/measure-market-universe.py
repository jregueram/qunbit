"""Dos lotes públicos independientes; no crea ni abre una cartera."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.markets import INTERVAL, MarketUniverse
from backend.cross_assets import snapshot
from collections import Counter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--with-cross-assets",
        action="store_true",
        help="Incluir referencias de las bolsas y metales",
    )
    args = parser.parse_args()
    dest = args.output
    with tempfile.TemporaryDirectory() as d:
        scanner = MarketUniverse(d, cross=snapshot if args.with_cross_assets else None)
        runs = []
        for i in range(2):
            if i:
                time.sleep(INTERVAL)
            scanner.refresh()
            page = scanner.query()
            runs.append(
                {
                    k: page[k]
                    for k in (
                        "distinct",
                        "batches",
                        "coverage",
                        "total_evaluations",
                        "rate",
                        "by_status",
                        "sources",
                        "observed_at",
                    )
                }
            )
            runs[-1]["venue_products"] = len(scanner.by_key)
            runs[-1]["products_by_venue"] = dict(
                Counter(r["venue"] for r in scanner.by_key.values())
            )
            runs[-1]["products_by_class"] = dict(
                Counter(r["asset_class"] for r in scanner.by_key.values())
            )
            runs[-1]["utc"] = datetime.fromtimestamp(
                page["observed_at"], timezone.utc
            ).isoformat()
        if not all(
            r["distinct"] > 1000
            and not any(s.get("error") for s in r["sources"].values())
            for r in runs
        ):
            raise SystemExit(
                "El recibo requiere dos lotes completos y más de mil activos."
            )
        data = {
            "scope": "Datos de mercado y referencias de consulta. Cada clave de plaza-producto se cuenta una vez en products. Los símbolos spot se deduplican por código base en distinct. Cero órdenes enviadas.",
            "formula_compra_bps": "10000*(bid_actual*(1-0.0005)*(1-0.001)/(ask_anterior*(1+0.0005)*(1+0.001))-1)",
            "formula_venta_bps": "10000*(bid_anterior*(1-0.0005)*(1-0.001)/(ask_actual*(1+0.0005)*(1+0.001))-1)",
            "fecha_fuente": "Cabecera Date del lote HTTP; las plazas no garantizan la hora del último cambio de cada par.",
            "runs": runs,
            "shortlist": scanner.shortlist(time.time(), 8),
        }
        dest.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        print(
            [
                (r["distinct"], r["venue_products"], r["rate"], r["by_status"])
                for r in runs
            ]
        )


if __name__ == "__main__":
    main()
