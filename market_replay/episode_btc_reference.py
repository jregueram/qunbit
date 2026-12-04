"""BTC/CHF midpoint return at the original timestamps and CHF notionals of closed owner episodes."""

import argparse
import hashlib
import json
from bisect import bisect_left
from collections import Counter
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from market_replay.episode_fx_attribution import observations
from paper_trading.v2_market import PAIRS, SCALE
from paper_trading.v2_stream import PUBLIC_SOURCES
from scripts.morning_paper import provenance, ro
from scripts.portfolio_exit_depth import routes

SNAPSHOT = "5c47d01a1abad23118c19dc916c1c0ccb45d736f685fc1f77e02e17466797417"
SELECTION = "f8363d70155b170dda776d4ecdf5600ec486e80b815a773ae95de7e6be411f98"
PRESERVED = "89f7e593af710e3e39f51e5f492c7181c53cd93715d0008a58346a39195d8eac"
CAPTURE = "e04176f08bc9f67fefd9a6a97a9e814f645c61822f5e79355cc824ce9ea894e0"
BTC = "kraken:" + PAIRS["BTC"]


def verified_file(path, digest):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Huella distinta de la registrada")
    return json.loads(raw)


def owner_prefix(db):
    rows = db.execute(
        "SELECT id,asset,side,at,units,gross,fee FROM fills ORDER BY id LIMIT 3"
    )
    return [list(row) for row in rows]


def near_target(at, times):
    index = bisect_left(times, at)
    return index < len(times) and times[index] - at <= 60


def archived_books(db, label, times):
    data = []
    low, high = times[0] - 60, times[-1]
    qry = "SELECT id,at,source,json_extract(books,'$.BTC') FROM cycles WHERE at BETWEEN ? AND ? ORDER BY id"
    for key, at, source, book in db.execute(qry, (low, high)):
        if source in PUBLIC_SOURCES and near_target(at, times):
            data.append(
                [f"{label}/cycles/{key}", at, json.loads(book or "null"), True, source]
            )
    tables = {
        r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    sources = {
        "market_mark_history": """SELECT first_cycle,recorded_at,source,native_book,fx_book FROM market_mark_history
           WHERE wallet_asset IN ('BTC','@kraken:XBTCHF') AND recorded_at BETWEEN ? AND ?""",
        "market_valuation_receipts": """SELECT wallet_asset,recorded_at,source,native_book,fx_book
           FROM market_valuation_receipts WHERE market_key=? AND recorded_at BETWEEN ? AND ?""",
        "market_fills": """SELECT rowid,at,json_extract(receipt,'$.source'),json_extract(receipt,'$.native_book'),
           json_extract(receipt,'$.fx_book') FROM market_fills WHERE market_key=?
           AND json_extract(receipt,'$.market_key')=market_key AND at BETWEEN ? AND ?""",
    }
    for table, sql in sources.items():
        if table not in tables:
            continue
        args = (low, high) if table == "market_mark_history" else (BTC, low, high)
        for key, at, source, native, fx in db.execute(sql, args):
            if not near_target(at, times) or native is None:
                continue
            try:
                route = routes(
                    "BTC", {"source": source, "fx_book": json.loads(fx or "null")}
                )
            except ValueError:
                continue
            if route == (BTC, None):
                data.append(
                    [
                        f"{label}/{table}/{key}/{at}",
                        at,
                        json.loads(native),
                        False,
                        source,
                    ]
                )
    return data


def capture(snapshot_path, selection_path, wallet, backups, preserved):
    snapshot, selection = (
        verified_file(snapshot_path, SNAPSHOT),
        verified_file(selection_path, SELECTION),
    )
    if selection["snapshot_sha256"] != SNAPSHOT:
        raise ValueError("La selección pertenece a otra cartera")
    fills = {
        f"{r['origen']}/{r['secuencia']}": r for r in snapshot["recibos_normalizados"]
    }
    selected = [
        r for r in selection["detalle"] if r["estado"] == "cerrado" and "chf" in r
    ]
    times = sorted(
        {fills[ref]["hora"] for row in selected for ref in row["referencias"]}
    )
    cases, tape = [], []
    with closing(ro(wallet)) as db:
        db.execute("BEGIN")
        anchor = owner_prefix(db)
        expected = [
            [
                f["secuencia"],
                f["saldo"],
                f["lado"],
                f["hora"],
                f["unidades_minimas"],
                f["bruto_centimos"],
                f["comision_centimos"],
            ]
            for f in snapshot["recibos_normalizados"]
            if f["origen"] == "núcleo"
        ][:3]
        if len(expected) != 3 or anchor != expected:
            raise ValueError("La base no corresponde a la cartera registrada")
        tape.extend(archived_books(db, wallet.parent.name, times))
        for row in selected:
            events = []
            for ref in row["referencias"]:
                f = fills[ref]
                raw = db.execute(
                    "SELECT receipt FROM market_fills WHERE rowid=?", (f["secuencia"],)
                ).fetchone()
                if f["origen"] != "ampliados" or not raw:
                    raise ValueError("Falta un recibo ampliado de la selección")
                _, native, fx, _ = observations(f, json.loads(raw[0]))
                events.append(
                    [
                        ref,
                        f["hora"],
                        f["lado"],
                        f["unidades_minimas"],
                        str(native.mid * fx.mid),
                    ]
                )
            expected_move = sum(
                Fraction(row["chf"][k])
                for k in ("movimiento_nativo", "movimiento_divisa")
            )
            cases.append(
                {
                    "events": events,
                    "net_cents": row["resultado_neto_centimos"],
                    "move": str(expected_move),
                }
            )
    for path in backups:
        with closing(ro(path)) as db:
            db.execute("BEGIN")
            if owner_prefix(db) != anchor:
                raise ValueError("La copia no comparte los primeros tres recibos")
            tape.extend(archived_books(db, path.parent.name, times))
    if preserved:
        for label, recorded_anchor, rows in verified_file(preserved, PRESERVED):
            if recorded_anchor != anchor:
                raise ValueError(
                    "El archivo de ciclos no comparte los primeros recibos"
                )
            for key, at, source, book in rows:
                if source in PUBLIC_SOURCES and near_target(at, times):
                    tape.append([f"{label}/cycles/{key}", at, book, True, source])
    unique = {}
    for receipt in tape:
        key = receipt[0]
        if key in unique and unique[key] != receipt:
            raise ValueError("Discrepancia entre un registro y su copia")
        unique[key] = receipt
    if len(cases) != 35 or sum(len(case["events"]) for case in cases) != 182:
        raise ValueError("Población distinta de la registrada")
    return {
        "snapshot_sha256": SNAPSHOT,
        "selection_sha256": SELECTION,
        "cases": cases,
        "books": [unique[key] for key in sorted(unique)],
        "bases": [wallet.parent.name, *(p.parent.name for p in backups)],
    }


def btc_at(at, tape):
    valid, examined = [], 0
    for ref, recorded, book, is_cycle, source in tape:
        if not 0 <= at - recorded <= 60:
            continue
        examined += 1
        if not isinstance(book, dict):
            continue
        try:
            if is_cycle:
                if source not in PUBLIC_SOURCES:
                    continue
            elif routes("BTC", {"source": source, "fx_book": None}) != (BTC, None):
                continue
            received = book.get("received_at")
            if (received is None and not is_cycle) or provenance(book, at) is None:
                continue
            known = max(recorded, float(received)) if received is not None else recorded
            if known > at or any(
                float(book[key]) > known for key in ("bid_at", "ask_at")
            ):
                continue
        except KeyError, TypeError, ValueError:
            continue
        valid.append(
            (
                known,
                (str(Fraction(str(book["bid"]))), str(Fraction(str(book["ask"])))),
                ref,
            )
        )
    if not valid:
        return {
            "state": "libro_antiguo_o_sin_procedencia"
            if examined
            else "sin_registro_en_60_s"
        }
    last = max(x[0] for x in valid)
    final = [x for x in valid if x[0] == last]
    pairs = {x[1] for x in final}
    if len(pairs) != 1:
        return {"state": "conflicto_en_ultimo_registro"}
    bid, ask = next(iter(pairs))
    return {
        "state": "admitido",
        "mid": str((Fraction(bid) + Fraction(ask)) / 2),
        "at": last,
        "ref": min(x[2] for x in final),
    }


def matched_interval(
    held_units, original_mid0_chf, original_mid1_chf, btc_mid0_chf, btc_mid1_chf
):
    """Two gross CHF moves on the same initial marked notional and the same holding interval."""
    p0, p1, btc0, btc1 = (
        Fraction(str(x))
        for x in (original_mid0_chf, original_mid1_chf, btc_mid0_chf, btc_mid1_chf)
    )
    if (
        not isinstance(held_units, int)
        or held_units < 0
        or min(p0, p1, btc0, btc1) <= 0
    ):
        raise ValueError("Exposición o precio inválido")
    holding = Fraction(held_units, SCALE)
    return holding * (p1 - p0), holding * p0 * (btc1 / btc0 - 1)


def analyze(data):
    if data["snapshot_sha256"] != SNAPSHOT or data["selection_sha256"] != SELECTION:
        raise ValueError("La evidencia identifica otra selección")
    tape = data["books"]
    cases = data["cases"]
    points = {}
    partial, complete = Counter(), Counter()
    net_excluded = 0
    counts = Counter()
    for case in cases:
        held, last, move, bench, eligible = 0, None, Fraction(0), Fraction(0), True
        for ref, at, side, qty, price in case["events"]:
            if ref in points or side not in ("buy", "sell") or qty <= 0:
                raise ValueError("Recibo duplicado o movimiento inválido")
            p = Fraction(price)
            if p <= 0:
                raise ValueError("Precio del activo inválido")
            current = points[ref] = btc_at(at, tape)
            if last:
                previous_at, previous_p, previous_book = last
                if at < previous_at or (at == previous_at and p != previous_p):
                    raise ValueError("Secuencia temporal ambigua")
                observed = Fraction(held, SCALE) * (p - previous_p)
                move += observed
                counts["intervalos"] += 1
                if previous_book["state"] == current["state"] == "admitido":
                    actual, benchmark = matched_interval(
                        held, previous_p, p, previous_book["mid"], current["mid"]
                    )
                    partial["activo_chf"] += actual
                    partial["btc_chf"] += benchmark
                    counts["intervalos_admitidos"] += 1
                    bench += benchmark
                else:
                    eligible = False
            held += qty if side == "buy" else -qty
            if held < 0:
                raise ValueError("Inventario negativo")
            last = at, p, current
        if held != 0 or len(case["events"]) < 2 or move != Fraction(case["move"]):
            raise ValueError("El episodio no reproduce el movimiento de los dos medios")
        if eligible:
            counts["episodios_completos"] += 1
            counts["completos_con_caida"] += move < 0
            counts["completos_por_debajo_de_btc"] += move < bench
            complete["activo_chf"] += move
            complete["btc_chf"] += bench
        else:
            net_excluded += case["net_cents"]

    def summary(counter, size):
        if not size:
            return None
        return {
            "activo_chf": round(float(counter["activo_chf"]), 6),
            "btc_chf": round(float(counter["btc_chf"]), 6),
            "activo_menos_btc_chf": round(
                float(counter["activo_chf"] - counter["btc_chf"]), 6
            ),
            "efectivo_chf": 0,
        }

    return {
        "episodios": len(cases),
        "recibos": len(points),
        "intervalos": counts["intervalos"],
        "por_estado": dict(Counter(v["state"] for v in points.values())),
        "intervalos_admitidos": counts["intervalos_admitidos"],
        "episodios_completos": counts["episodios_completos"],
        "completos_con_caida": counts["completos_con_caida"],
        "completos_por_debajo_de_btc": counts["completos_por_debajo_de_btc"],
        "resultado_primario": summary(complete, counts["episodios_completos"]),
        "subtotal_intervalos_cubiertos": summary(
            partial, counts["intervalos_admitidos"]
        ),
        "neto_paper_excluido_centimos": net_excluded,
        "extremos": points,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--evidence", type=Path)
    group.add_argument("--snapshot", type=Path)
    parser.add_argument("--selection", type=Path)
    parser.add_argument("--wallet", type=Path)
    parser.add_argument("--backup", type=Path, action="append", default=[])
    parser.add_argument("--preserved-cycles", type=Path)
    parser.add_argument("--private-output", type=Path)
    args = parser.parse_args()
    if args.snapshot and not (args.wallet and args.selection):
        parser.error("--snapshot requiere --wallet y --selection")
    data = (
        verified_file(args.evidence, CAPTURE)
        if args.evidence
        else capture(
            args.snapshot,
            args.selection,
            args.wallet,
            args.backup,
            args.preserved_cycles,
        )
    )
    report = analyze(data)
    if args.private_output:
        with args.private_output.open("x", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
    print(
        json.dumps(
            {k: v for k, v in report.items() if k != "extremos"},
            indent=2,
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    main()
