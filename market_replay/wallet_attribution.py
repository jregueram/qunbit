"""Reconcile inception-to-date paper P/L by wallet instrument in a single read snapshot."""

import argparse
import json
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from paper_trading.v2_market import stamp
from paper_trading.v2_sizing import value
from scripts.morning_paper import account, fill_records, provenance, ro, wallet_marks


def reconcile(db, clock=time.time):
    observed = account(db, clock)  # Opens the read transaction shared by every query below.
    by_asset = defaultdict(Counter)
    expected_cash = 0
    deposits = [dict(row) for row in db.execute("SELECT asset,units,value_cents,at FROM funding ORDER BY at,id")]
    receipts = []
    for deposit in deposits:
        asset, units, contributed = (deposit[k] for k in ("asset", "units", "value_cents"))
        if asset == "CHF":
            if units != contributed:
                raise ValueError("Aportación CHF incoherente")
            expected_cash += units
        else:
            row = by_asset[asset]
            row["units"] += units
            row["funded"] += contributed
    for source, fill, book, _ in fill_records(db, {"core": 0, "extended": 0}):
        side, units, gross, fee = (fill[k] for k in ("side", "units", "gross", "fee"))
        if side not in ("buy", "sell") or units <= 0 or gross <= 0 or fee < 0:
            raise ValueError("Recibo incompatible con la contabilidad spot")
        flow_sign = -1 if side == "buy" else 1
        row = by_asset[fill["wallet_asset"]]
        row["units"] -= flow_sign * units
        row["flow"] += flow_sign * gross
        row["fees"] += fee
        row["fills"] += 1
        expected_cash += flow_sign * gross - fee
        middle = provenance(book, fill["at"])
        receipts.append(dict(origen=source, secuencia=fill["seq"], saldo=fill["wallet_asset"], hora=fill["at"],
                             lado=side, unidades_minimas=units, bruto_centimos=gross, comision_centimos=fee,
                             libro_chf=book))
        if middle is not None:
            signed_mid = flow_sign * value(units, middle)
            row["mid_flow"] += signed_mid
            row["observed_cost"] += signed_mid - flow_sign * gross
            row["covered"] += 1

    books = json.loads(db.execute("SELECT books FROM cycles WHERE id=?", (observed["cycle"],)).fetchone()[0])
    marks = {k: (units, mark, fresh) for k, units, mark, fresh in wallet_marks(db, books, observed["at"])}
    if expected_cash != marks.pop("CHF", (0, 0, True))[0]:
        raise ValueError("Los recibos y aportaciones no reproducen el efectivo")
    instruments = {}
    for asset in sorted(marks.keys() | by_asset.keys()):
        row = by_asset[asset]
        held, mark, fresh = marks.get(asset, (0, 0, True))
        if held != row["units"] or held < 0:
            raise ValueError("Los recibos y aportaciones no reproducen las unidades")
        net = None if mark is None else mark + row["flow"] - row["fees"] - row["funded"]
        complete_cost = row["covered"] == row["fills"]
        market = None if mark is None or not complete_cost else mark + row["mid_flow"] - row["funded"]
        if market is not None and market - row["observed_cost"] - row["fees"] != net:
            raise ValueError("El desglose por instrumento no cuadra")
        instruments[asset] = dict(
            unidades_minimas=held, valor_centimos=mark, marca_vigente=fresh if held else None,
            recibos=row["fills"], recibos_con_medio=row["covered"],
            comisiones_centimos=row["fees"], coste_ejecucion_cubierto_centimos=row["observed_cost"],
            movimiento_mercado_centimos=market, resultado_neto_centimos=net,
        )

    rows = instruments.values()
    def total(field):
        values = [row[field] for row in rows]
        return None if None in values else sum(values)

    net = total("resultado_neto_centimos")
    fees = total("comisiones_centimos")
    count = total("recibos")
    if (count != observed["core_n"] + observed["extended_n"]
            or fees != observed["core_fees"] + observed["extended_fees"]
            or (net is not None and net != observed["equity"] - observed["capital"])):
        raise ValueError("La atribución no reconcilia con el libro de la cartera")
    losses = sorted(row["resultado_neto_centimos"] for row in rows
                    if row["resultado_neto_centimos"] is not None and row["resultado_neto_centimos"] < 0)
    identified_moves = [row["movimiento_mercado_centimos"] for row in rows
                        if row["movimiento_mercado_centimos"] is not None]
    summary = dict(
        resultado_neto_centimos=net, movimiento_mercado_centimos=total("movimiento_mercado_centimos"),
        saldos_con_desglose=len(identified_moves), movimiento_en_saldos_con_desglose_centimos=sum(identified_moves),
        comisiones_centimos=fees, coste_ejecucion_cubierto_centimos=total("coste_ejecucion_cubierto_centimos"),
        recibos=count, recibos_con_medio=total("recibos_con_medio"), saldos_analizados=len(rows),
        posiciones_abiertas=observed["held"], marcas_antiguas=observed["stale"], sin_marca=observed["missing"],
        tres_mayores_perdidas_centimos=sum(losses[:3]) if net is not None else None,
    )
    return dict(corte_utc=stamp(observed["at"]), ciclo=observed["cycle"], resumen=summary, saldos=instruments,
                aportaciones=deposits, efectivo_centimos=expected_cash, recibos_normalizados=receipts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--private-output", type=Path, help="Archivo nuevo para guardar el detalle por saldo")
    args = parser.parse_args()
    with closing(ro(args.db)) as db:
        result = reconcile(db)
    if args.private_output:
        with args.private_output.open("x", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
    print(json.dumps({key: result[key] for key in ("corte_utc", "ciclo", "resumen")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
