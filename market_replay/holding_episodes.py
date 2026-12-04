"""Reconcile paper inventory spells against an existing inception-to-date account snapshot."""

import argparse
import json
import math
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import groupby, pairwise
from pathlib import Path
from statistics import median

from market_replay.wallet_attribution import reconcile
from paper_trading.v2_market import stamp
from paper_trading.v2_sizing import value
from scripts.morning_paper import provenance, ro


@dataclass(frozen=True)
class Movement:
    at: float
    journal: str
    sequence: int
    side: str
    units: int
    gross: int
    fee: int
    mid: Decimal | None
    origin: str
    route: str
    rule: str | None


def seconds(at):
    if isinstance(at, str):
        instant = datetime.fromisoformat(at)
        if instant.tzinfo is None:
            raise ValueError("Fecha sin huso horario")
        at = instant.timestamp()
    if not math.isfinite(at):
        raise ValueError("Fecha no finita")
    return at


def entry_rule(fill, row):
    """Only identify an entry rule from a matched archived decision and its dated inputs."""
    try:
        when = row["decision_at"]
        if not (row["origin"] == "automatic" and row["side"] == "buy" and when <= fill["hora"]):
            return None
        if fill["origen"] == "núcleo":
            chosen, history = (json.loads(row[key] or "null") for key in ("evidence", "history"))
            if not chosen or not history or chosen["asset"] != fill["saldo"] or chosen["side"] != "buy":
                return None
            window = chosen["window"]
            times = [seconds(history[k]) for k in ("first_close_at", "last_close_at", "latest_received_at")]
            if not (history["bars"] >= window and times[0] <= times[1] <= times[2] <= when
                    and provenance(fill["libro_chf"], when) is not None):
                return None
        else:
            chosen = json.loads(row["evidence"] or "null")
            if not (chosen and row["decision_asset"] == row["market"] and row["decision_side"] == "buy"
                    and fill["hora"] < row["expires"] and chosen["quote_currency"] == row["quote"]
                    and provenance(chosen["native_book"], when) is not None):
                return None
            bars = chosen["last_closes"]
            window = chosen["window"]
            if (len(bars) != 5 or any(not 0 < b["close_at"] <= b["known_at"] <= when
                    or not math.isfinite(b["price"]) or b["price"] <= 0 for b in bars)
                    or any(b["close_at"] - a["close_at"] != 300 for a, b in pairwise(bars))):
                return None
        if isinstance(window, int) and window > 0 and isinstance(chosen["rule"], str) and chosen["rule"]:
            return f"{chosen['rule']}/{window}"
    except (TypeError, KeyError, ValueError, ArithmeticError):
        return None
    return None


def metadata(db, snapshot):
    """An old export can be enriched only with receipts that match its original evidence."""
    fills = {(f["origen"], f["secuencia"]): f for f in snapshot["recibos_normalizados"]}
    if len(fills) != len(snapshot["recibos_normalizados"]):
        raise ValueError("Identificador de recibo duplicado")
    queries = {
        "núcleo": """SELECT f.id seq,f.asset balance,f.side,f.at,f.units,f.gross,f.fee,
                   'automatic' origin,'núcleo/'||f.asset market,s.at decision_at,
                   json_extract(c.books,'$.'||f.asset) book,
                   json_extract(s.report,'$.'||f.asset||'.selected') evidence,
                   json_extract(s.report,'$.'||f.asset||'.history') history
                   FROM fills f LEFT JOIN cycles c ON c.id=f.cycle LEFT JOIN scans s ON s.cycle=f.cycle
                   WHERE f.id<=?""",
        "ampliados": """SELECT rowid seq,wallet_asset balance,market_key market,origin,side,at,units,gross,fee,
                      json_extract(receipt,'$.book') book,json_extract(receipt,'$.committee.signal_evidence') evidence,
                      json_extract(receipt,'$.committee.asset') decision_asset,
                      json_extract(receipt,'$.committee.side') decision_side,
                      json_extract(receipt,'$.committee.decision_at') decision_at,
                      json_extract(receipt,'$.committee.expires_at') expires,json_extract(receipt,'$.quote_currency') quote
                      FROM market_fills WHERE rowid<=?""",
    }
    out = {}
    for source, query in queries.items():
        limit = max((seq for kind, seq in fills if kind == source), default=0)
        for row in db.execute(query, (limit,)):
            key = (source, row["seq"])
            f = fills.get(key)
            if (f is None or [row[x] for x in ("balance","side","at","units","gross","fee")]
                    != [f[x] for x in ("saldo","lado","hora","unidades_minimas","bruto_centimos","comision_centimos")]
                    or json.loads(row["book"] or "null") != f["libro_chf"]):
                raise ValueError("El recibo de la base y la instantánea difieren")
            out[key] = (row["origin"], row["market"], entry_rule(f, row))
    if out.keys() != fills.keys():
        raise ValueError("Faltan recibos de la instantánea")
    return out


def describe(events, number, units_left, mark, end):
    gross = Counter()
    refs, missing, entries = [], [], []
    sources, entry_sources, routes = set(), set(), set()
    fees = covered_cost = 0
    for event in events:
        ref = f"{event.journal}/{event.sequence}"
        refs.append(ref)
        routes.add(event.route)
        sources.add(event.origin)
        gross[event.side] += event.gross
        if event.side in ("buy", "funding"):
            entry_sources.add(event.origin)
        if event.side == "buy":
            entries.append(dict(recibo=ref, regla=event.rule, origen=event.origin, ruta=event.route))
        if event.side == "funding":
            continue
        fees += event.fee
        if event.mid is None:
            missing.append(ref)
        else:
            sign = 1 if event.side == "buy" else -1
            covered_cost += sign * (event.gross - value(event.units, event.mid))
    net = None if mark is None else mark + gross["sell"] - gross["buy"] - gross["funding"] - fees
    rules = [entry["regla"] for entry in entries]
    if len(entry_sources) > 1:
        label = "entradas_mixtas"
    elif entry_sources == {"aportación"}:
        label = "aportación_en_especie"
    elif entry_sources == {"manual"}:
        label = "manual"
    elif entry_sources != {"automatic"} or any(r is None for r in rules):
        label = "regla_sin_acreditar"
    elif len(set(rules)) > 1:
        label = "varias_reglas"
    else:
        label = rules[0]
    return dict(numero=number, estado="abierto" if units_left else "cerrado",
                inicio_utc=stamp(events[0].at), fin_o_corte_utc=stamp(end),
                segundos=end-events[0].at, unidades_abiertas=units_left, marca_centimos=mark,
                origenes_entradas=sorted(entry_sources), origenes_todos=sorted(sources), rutas=sorted(routes),
                regla_entradas=label, evidencia_compras=entries, referencias=refs, sin_medio=missing,
                compras=len(rules), ventas=sum(e.side=="sell" for e in events),
                aportado_centimos=gross["funding"], comprado_centimos=gross["buy"],
                vendido_centimos=gross["sell"], comisiones_centimos=fees,
                coste_ejecucion_cubierto_centimos=covered_cost, resultado_neto_centimos=net,
                movimiento_mercado_centimos=net+fees+covered_cost if net is not None and not missing else None)


def summarize(rows):
    priced = [r["resultado_neto_centimos"] for r in rows if r["resultado_neto_centimos"] is not None]
    market = [r["movimiento_mercado_centimos"] for r in rows if r["movimiento_mercado_centimos"] is not None]
    return dict(episodios=len(rows), con_marca=len(priced), con_desglose=len(market),
                compras=sum(r["compras"] for r in rows), ventas=sum(r["ventas"] for r in rows),
                compras_con_regla=sum(entry["regla"] is not None for r in rows for entry in r["evidencia_compras"]),
                con_perdida_neta=sum(v < 0 for v in priced),
                con_perdida_antes_de_comision=sum(
                    r["resultado_neto_centimos"] + r["comisiones_centimos"] < 0 for r in rows
                    if r["resultado_neto_centimos"] is not None
                ),
                con_movimiento_negativo=sum(v < 0 for v in market),
                comisiones_centimos=sum(r["comisiones_centimos"] for r in rows),
                resultado_neto_centimos=sum(priced) if len(priced)==len(rows) else None,
                resultado_conocido_centimos=sum(priced), movimiento_cubierto_centimos=sum(market),
                coste_ejecucion_cubierto_centimos=sum(r["coste_ejecucion_cubierto_centimos"] for r in rows),
                mediana_duracion_segundos=median(r["segundos"] for r in rows) if rows else None)


def episodes(snapshot, evidence=None):
    evidence = evidence or {}
    cutoff = seconds(snapshot["corte_utc"])
    events = defaultdict(list)
    for i, d in enumerate(snapshot["aportaciones"], 1):
        if d["asset"] != "CHF":
            events[d["asset"]].append(Movement(seconds(d["at"]), "aporte", i, "funding", d["units"],
                                               d["value_cents"], 0, None, "aportación", "aportación", None))
    seen = set()
    for f in snapshot["recibos_normalizados"]:
        key = (f["origen"], f["secuencia"])
        if key in seen:
            raise ValueError("Identificador de recibo duplicado")
        seen.add(key)
        info = evidence.get(key, ("sin_acreditar", f["origen"], None))
        events[f["saldo"]].append(Movement(seconds(f["hora"]), *key, f["lado"], f["unidades_minimas"],
                                          f["bruto_centimos"], f["comision_centimos"],
                                          provenance(f["libro_chf"], f["hora"]), *info))
    result = []
    for asset, balance in snapshot["saldos"].items():
        rows = []
        units, current = 0, []
        ordered = sorted(events.pop(asset, []), key=lambda e: (e.at, e.journal, e.sequence))
        for when, simultaneous in groupby(ordered, key=lambda e: e.at):
            batch = list(simultaneous)
            if (len({e.journal for e in batch}) > 1 and any(e.side == "sell" for e in batch)
                    and any(e.side != "sell" for e in batch)):
                raise ValueError("Orden entre diarios simultáneos desconocido")
            for e in batch:
                if when > cutoff or e.side not in ("buy", "sell", "funding") or e.units <= 0 or e.gross < 0 or e.fee < 0:
                    raise ValueError("Movimiento de inventario inválido")
                units += -e.units if e.side == "sell" else e.units
                if units < 0:
                    raise ValueError("Una venta precede a su inventario")
                current.append(e)
                if units == 0:
                    rows.append(describe(current, len(rows)+1, 0, 0, when))
                    current = []
        if current:
            rows.append(describe(current, len(rows)+1, units, balance["valor_centimos"], cutoff))
        totals = summarize(rows)
        if (units != balance["unidades_minimas"] or totals["resultado_neto_centimos"] != balance["resultado_neto_centimos"]
                or totals["comisiones_centimos"] != balance["comisiones_centimos"]
                or totals["compras"] + totals["ventas"] != balance["recibos"]
                or totals["coste_ejecucion_cubierto_centimos"] != balance["coste_ejecucion_cubierto_centimos"]):
            raise ValueError("Los episodios no concilian con el saldo")
        for row in rows:
            row["saldo"] = asset
            row["marca_vigente"] = balance["marca_vigente"] if row["estado"]=="abierto" else None
        result.extend(rows)
    summary = summarize(result)
    if events or summary["resultado_neto_centimos"] != snapshot["resumen"]["resultado_neto_centimos"]:
        raise ValueError("Diferencia con el total de la cartera")
    by_rule, by_origin, by_route = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in result:
        by_rule[row["regla_entradas"]].append(row)
        by_origin[" + ".join(row["origenes_entradas"])].append(row)
        by_route[" + ".join(row["rutas"])].append(row)
    return dict(corte_utc=snapshot["corte_utc"], ciclo=snapshot["ciclo"], total=summary,
                por_estado={s:summarize([r for r in result if r["estado"]==s]) for s in ("abierto","cerrado")},
                por_regla={k:summarize(v) for k,v in sorted(by_rule.items())},
                por_origen_entrada={k:summarize(v) for k,v in sorted(by_origin.items())},
                por_ruta={k:summarize(v) for k,v in sorted(by_route.items())}, episodios=result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Libro para capturar cartera o cotejar los recibos de la foto")
    parser.add_argument("--snapshot", type=Path, help="Expediente privado de wallet_attribution")
    parser.add_argument("--private-output", type=Path)
    args = parser.parse_args()
    if not (args.db or args.snapshot):
        parser.error("Se requiere --db o --snapshot")
    snap = json.loads(args.snapshot.read_bytes()) if args.snapshot else None
    if args.db:
        with closing(ro(args.db)) as db:
            if snap is None:
                snap = reconcile(db)
            else:
                db.execute("BEGIN")
            evidence = metadata(db, snap)
    else:
        evidence = {}
    result = episodes(snap, evidence)
    if args.private_output:
        with args.private_output.open("x", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
    print(json.dumps({k:v for k,v in result.items() if k not in ("episodios", "por_ruta")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
