"""Reconcile observed trades against the fixed inventory at archived CHF valuation times."""

import argparse
import hashlib
import json
import os
from collections import Counter
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time

from backend.verdicts import readonly
from paper_trading.v2_market import PAIRS, SCALE, stamp
from paper_trading.v2_sizing import value
from scripts.frozen_portfolio import ROOT, TTL, compared, equity, revision


def mid(book, at):
    bid, ask = D(str(book["bid"])), D(str(book["ask"]))
    if not 0 < bid <= ask or not all(
        0 <= at - book[k] <= TTL for k in ("bid_at", "ask_at", "received_at")
    ):
        raise ValueError("Libro sin precios vigentes en su propio corte")
    answer = (bid + ask) / 2
    if "mid" in book and answer != D(str(book["mid"])):
        raise ValueError("Punto medio incompatible")
    return answer


def events(db, ref, end):
    genesis = db.execute(
        "SELECT id,asset,units,value_cents,at FROM funding WHERE id='genesis'"
    ).fetchone()
    if (
        not genesis
        or hashlib.sha256(json.dumps(list(genesis)).encode()).hexdigest()
        != ref["owner"]
    ):
        raise ValueError(
            "La autoridad de los recibos difiere del inventario de partida"
        )
    items = []
    core = db.execute(
        """SELECT f.*,c.books,c.source FROM fills f JOIN cycles c ON f.cycle=c.id
                   WHERE f.id>? AND f.at<=? ORDER BY f.id""",
        (ref["core"], end),
    )
    for r in core:
        book = json.loads(r["books"]).get(r["asset"]) or {}
        items.append(
            {
                "id": f"C-{r['id']}",
                "dep": r["asset"],
                "market": "kraken:" + PAIRS[r["asset"]],
                "kind": r["side"],
                "origin": "automatic",
                "at": r["at"],
                "units": r["units"],
                "gross": r["gross"],
                "fee": r["fee"],
                "fill_price_chf": r["price"],
                "source": r["source"],
                "book": book,
            }
        )
    for r in db.execute(
        "SELECT * FROM market_fills WHERE rowid>? AND at<=? ORDER BY rowid",
        (ref["extended"], end),
    ):
        rec = json.loads(r["receipt"])
        advisor = rec.get("committee") or {}
        signal = advisor.get("signal_evidence") or {}
        if (
            rec["side"],
            rec["market_key"],
            rec["origin"],
            D(str(rec["quantity"])) * SCALE,
        ) != (r["side"], r["market_key"], r["origin"], r["units"]):
            raise ValueError("Identidad o unidades del recibo incompatibles")
        if (D(str(rec["gross_chf"])) * 100, D(str(rec["fee_chf"])) * 100) != (
            r["gross"],
            r["fee"],
        ):
            raise ValueError(
                "Bruto o comisión del recibo incompatibles con la contabilidad"
            )
        items.append(
            {
                "id": rec["id"],
                "dep": r["wallet_asset"],
                "market": r["market_key"],
                "kind": r["side"],
                "origin": r["origin"],
                "at": r["at"],
                "units": r["units"],
                "gross": r["gross"],
                "fee": r["fee"],
                "fill_price_chf": str(rec["price_chf"]),
                "source": rec["source"],
                "book": rec.get("book") or {},
                "signal": {
                    "regla": signal.get("rule"),
                    "ventana": signal.get("window"),
                    "fuente": signal.get("source"),
                    "cambio_pct": signal.get("signal_change_pct"),
                    "variacion_regla_pct": signal.get("rule_edge_pct"),
                    "coste_vuelta_pct": signal.get("roundtrip_cost_pct"),
                    "ciclo": advisor.get("signal_cycle"),
                    "factor_comite": advisor.get("factor"),
                    "veto_comite": advisor.get("veto"),
                    "qpu": rec.get("quantum_status"),
                }
                if advisor
                else None,
            }
        )
    capital = 0
    for r in db.execute("SELECT * FROM funding ORDER BY rowid"):
        at = datetime.fromisoformat(r["at"]).timestamp()
        if capital < ref["capital"]:
            capital += r["value_cents"]
            if at > ref["at"] or capital > ref["capital"]:
                raise ValueError("Aportaciones del inventario inicial incompatibles")
            continue
        if at <= end:
            items.append(
                {
                    "id": r["id"],
                    "dep": r["asset"],
                    "market": None,
                    "kind": "funding",
                    "origin": "deposit",
                    "at": at,
                    "units": r["units"],
                    "gross": r["value_cents"],
                    "fee": 0,
                }
            )
    if capital != ref["capital"] or any(e["at"] < ref["at"] for e in items):
        raise ValueError("Límites de la revisión sin corroborar")
    return sorted(items, key=lambda e: (e["at"], e["kind"] != "funding", e["id"]))


def attribute(anchor, cut, at, transactions):
    frozen = anchor["holdings"]
    holdings = Counter(frozen)
    if (
        cut["activos_necesarios"] != cut["activos_valorados"]
        or cut.get("faltan")
        or not cut["resultado"]
    ):
        raise ValueError("Comparación sin cobertura")
    marks = cut["libros"]
    rates = {k: mid(book, at) for k, book in marks.items()}
    if len(rates) != cut["activos_necesarios"]:
        raise ValueError("Número de libros incompatible")
    rows = []
    spent = Counter()
    fees = Counter()
    marked = Counter()
    as_filled = Counter()
    missing = Counter()
    count = Counter()
    added = 0
    for event in transactions:
        if event["at"] > at:
            continue
        dep, kind = event["dep"], event["kind"]
        if (
            event["units"] <= 0
            or event["gross"] <= 0
            or event["fee"] < 0
            or kind not in {"funding", "buy", "sell"}
        ):
            raise ValueError("Importe o operación incompatible")
        sign = -1 if kind == "sell" else 1
        units = event["units"] * sign
        start = holdings[dep]
        holdings[dep] += units
        if holdings[dep] < 0:
            raise ValueError("Cantidad vendida superior a la posición")
        cash = -sign * event["gross"]
        if kind == "funding":
            added += event["gross"]  # Matching contribution to the CHF benchmark.
        else:
            if dep == "CHF":
                raise ValueError(
                    "Divisa de liquidación recibida como depósito negociado"
                )
            holdings["CHF"] += cash - event["fee"]
        if dep == "CHF":
            change = units  # CHF is accounted in cents, not in token units.
        elif dep in rates:
            change = value(holdings[dep], rates[dep]) - value(start, rates[dep])
        else:
            change = (
                None  # Round trip opened and closed between cuts with no final price.
            )
        booked = None
        if kind != "funding":
            try:
                booked = mid(event["book"], event["at"])
            except KeyError, ValueError, TypeError:
                pass
        execution_mark = (
            value(holdings[dep], booked) - value(start, booked)
            if booked is not None
            else None
        )
        difference = None if change is None else change + cash - event["fee"]
        rows.append(
            {
                "id": event["id"],
                "utc": stamp(event["at"]),
                "deposito": dep,
                "mercado": event["market"],
                "lado": kind,
                "origen": event["origin"],
                "unidades_enteras": event["units"],
                "cotizacion_ejecutada_chf": event.get("fill_price_chf"),
                "bruto_centimos": event["gross"],
                "comision_centimos": event["fee"],
                "fuente_ejecucion": event.get("source"),
                "decision_registrada": event.get("signal"),
                "medio_ejecucion_chf": str(booked) if booked is not None else None,
                "medio_corte_chf": str(rates[dep]) if dep in rates else None,
                "cambio_valor_unidades_centimos": change,
                "ejecucion_frente_medio_centimos": None
                if execution_mark is None
                else cash + execution_mark,
                "movimiento_tras_ejecucion_centimos": None
                if execution_mark is None or change is None
                else change - execution_mark,
                "aportacion_frente_chf_centimos": difference
                if kind == "funding"
                else None,
                "diferencia_centimos": difference,
            }
        )
        spent[dep] += cash
        fees[dep] += event["fee"]
        count[dep] += 1
        if change is not None:
            marked[dep] += change
        if execution_mark is not None:
            as_filled[dep] += cash + execution_mark
        elif kind != "funding":
            missing[dep] += 1
    if set(marks) != {
        k
        for k in set(holdings) | set(frozen)
        if k != "CHF" and (holdings[k] or frozen.get(k, 0))
    }:
        raise ValueError(
            "Los libros publicados y los depósitos reconstruidos no coinciden"
        )
    for key, want, actual in (
        (
            "efectivo_activo_centimos",
            cut.get("efectivo_activo_centimos"),
            holdings["CHF"],
        ),
        ("aportaciones_centimos", cut.get("aportaciones_centimos"), added),
    ):
        if want is not None and want != actual:
            raise ValueError("No cuadra " + key)
    total = compared(holdings, frozen, marks, added, anchor["revision"]["equity"])
    if total != cut["resultado"]:
        raise ValueError("No se reproducen ambos patrimonios y P/L publicados")
    groups = {}
    for dep, n in count.items():
        net = spent[dep] + marked[dep] - fees[dep]
        trades = [r for r in rows if r["deposito"] == dep]
        detailed = all(r["diferencia_centimos"] is not None for r in trades)
        if detailed and net != sum(r["diferencia_centimos"] for r in trades):
            raise ValueError("El desglose por recibo no cuadra con el depósito")
        groups[dep] = {
            "operaciones_y_aportes": n,
            "inicial_unidades": frozen.get(dep, 0),
            "final_unidades": holdings[dep],
            "fuente_valoracion": marks.get(dep, {}).get("source"),
            "origen_valoracion": marks.get(dep, {}).get("origin"),
            "recibido_utc": stamp(marks[dep]["received_at"]) if dep in marks else None,
            "medio_corte_chf": str(rates[dep]) if dep in rates else None,
            "flujo_de_caja_menos_aportaciones_centimos": spent[dep],
            "comision_centimos": fees[dep],
            "cambio_valor_unidades_centimos": marked[dep],
            "diferencia_centimos": net,
            "asignacion_por_recibo_completa": detailed,
            "recibos_sin_medio_ejecucion": missing[dep],
            "ejecucion_frente_medio_centimos": None if missing[dep] else as_filled[dep],
            "movimiento_tras_ejecucion_centimos": sum(
                r["movimiento_tras_ejecucion_centimos"]
                for r in trades
                if r["lado"] != "funding"
            )
            if detailed and not missing[dep]
            else None,
        }
    if (
        sum(g["diferencia_centimos"] for g in groups.values())
        != total["diferencia_real_menos_conservar_centimos"]
    ):
        raise ValueError(
            "La atribución al céntimo no reconcilia con el diferencial publicado"
        )
    return {
        "corte_utc": stamp(at),
        "cobertura_activos": len(rates),
        "resultado": total,
        "aportaciones_centimos": added,
        "comisiones_centimos": sum(fees.values()),
        "origen_y_lado": dict(Counter(r["origen"] + "/" + r["lado"] for r in rows)),
        "depositos": groups,
        "recibos": rows,
    }


def report(directory, through=None):
    ref = revision(directory / "morning-monitor" / "observation.sqlite3")
    with closing(
        readonly(directory / "comparacion-inventario" / "observacion.sqlite3")
    ) as db:
        raw, digest = db.execute(
            "SELECT body,digest FROM baseline WHERE id=?", (ref["id"],)
        ).fetchone()
        anchor = json.loads(raw)
        if (
            hashlib.sha256(raw.encode()).hexdigest() != digest
            or anchor["revision"] != ref
            or equity(anchor["holdings"], anchor["marks"]) != ref["equity"]
        ):
            raise ValueError("Ancla o patrimonio sin reconciliar")
        cuts = db.execute(
            """SELECT at,complete,body FROM (SELECT at,complete,body FROM samples UNION SELECT at,complete,body FROM archive)
                           WHERE at BETWEEN ? AND ? ORDER BY at""",
            (ref["at"], through if through is not None else time()),
        ).fetchall()
    full = [(at, json.loads(body)) for at, complete, body in cuts if complete]
    if not full:
        raise ValueError("Ningún corte completo disponible")
    with closing(readonly(directory / "paper_v2.sqlite3")) as db:
        trades = events(db, ref, full[-1][0])
    evolution = []
    previous = {}
    for at, cut in full:
        latest = attribute(anchor, cut, at, trades)
        signed = {k: r["diferencia_centimos"] for k, r in latest["depositos"].items()}
        changes = {
            k: signed.get(k, 0) - previous.get(k, 0)
            for k in sorted(set(signed) | set(previous))
        }
        evolution.append(
            {
                "corte_utc": stamp(at),
                "cobertura_activos": latest["cobertura_activos"],
                "diferencia_centimos": sum(signed.values()),
                "origen_y_lado": latest["origen_y_lado"],
                "atribucion_centimos": signed,
                "variacion_desde_corte_completo_previo_centimos": changes,
            }
        )
        previous = signed
    return {
        "revision_utc": stamp(ref["at"]),
        "cortes_totales": len(cuts),
        "cortes_completos": len(full),
        "ultimo_observado_utc": stamp(cuts[-1][0]),
        "ultimo_observado_completo": bool(cuts[-1][1]),
        "ultimo_completo": latest,
        "evolucion": evolution,
        "metodo": "Cada recibo usa la variación de valor de las unidades de su depósito al precio medio CHF del corte. Redondeo al céntimo por saldo. El precio ejecutado incorpora diferencial, deslizamiento, FX y redondeos disponibles. Las comisiones se descuentan una vez. Una aportación se enfrenta a su mismo crédito en CHF. Los cortes incompletos no se interpolan. La descomposición describe lo observado y no predice la rentabilidad.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=ROOT / "data/qunbit-v02")
    parser.add_argument(
        "--through",
        type=datetime.fromisoformat,
        help="Límite ISO 8601 con zona horaria",
    )
    args = parser.parse_args()
    if args.through and args.through.tzinfo is None:
        parser.error("El límite temporal necesita zona horaria")
    directory = args.data
    result = report(directory, args.through.timestamp() if args.through else None)
    suffix = (
        "_"
        + datetime.fromisoformat(result["ultimo_completo"]["corte_utc"]).strftime(
            "%Y%m%dT%H%M%SZ"
        )
        if args.through
        else ""
    )
    path = (
        directory
        / "comparacion-inventario"
        / f"atribucion_operar_conservar{suffix}.json"
    )
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        tmp = Path(handle.name)
        json.dump(result, handle, ensure_ascii=False, allow_nan=False, indent=2)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    print(result["ultimo_completo"]["corte_utc"], result["cortes_completos"], path)
