"""Describe native spot price moves following the opening fill of a reconciled paper episode."""

import argparse
from collections import Counter
from contextlib import closing
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
from statistics import median

from market_replay import holding_episodes as ledger
from paper_trading.market_orders import FX
from scripts.morning_paper import provenance, ro
from scripts.portfolio_exit_depth import routes

SNAPSHOT_SHA = "23668e154daa34c65b8aabaad7f6d7acea1c1983409f7add11072ef23891d818"
ENTRY_EVIDENCE_SHA = "67961f1fe58ac574467d3d76f898bb0de489976136d31592a059e6586e0620cd"
HORIZONS = (15, 5, 60)
QUALIFIED = ("en_plazo", "tardia")


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def grid_close(at, minutes):
    return math.ceil((at + 60 * minutes) / 300) * 300


def native_mid(row):
    """Resolve legacy quote currency from the recorded conversion route when omitted."""
    at, receipt = row["at"], row["receipt"]
    try:
        if (receipt["market_key"] != row["market"] or receipt["side"] != "buy"
                or abs(ledger.seconds(receipt["at"]) - at) > .000001):
            return None
        _, fx_key = routes("@" + row["market"], receipt)
        quote = next((name for name, pair in FX.items() if fx_key == "kraken:" + pair), None) if fx_key else "CHF"
        if not quote or receipt.get("quote_currency", quote) != quote:
            return None
        book = receipt["native_book"]
        if book.get("received_at") is None:
            return None
        return provenance(book, at)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None


def classify(mid, target, cutoff, price_row, activity_row):
    if target > cutoff:
        return "horizonte_posterior", None
    if mid is None:
        return "sin_libro_nativo_vigente", None
    if not price_row or not target <= price_row["known"] <= cutoff:
        return "sin_barra_conocida", None
    price = Decimal(str(price_row["close_price"]))
    if not price.is_finite() or price <= 0:
        return "precio_invalido", None
    if (not activity_row or not target <= activity_row["known"] <= cutoff
            or activity_row["close_price"] != price_row["close_price"] or activity_row["traded"] not in (0, 1)):
        return "sin_prueba_de_actividad", None
    if not activity_row["traded"]:
        return "sin_negociacion", None
    available = max(price_row["known"], activity_row["known"])
    return ("en_plazo" if available <= target + 60 else "tardia"), 100 * (price / mid - 1)


def first_receipts(episodes):
    selected, excluded = [], Counter()
    for episode in episodes:
        source, seq = episode["referencias"][0].split("/")
        if source == "ampliados":
            selected.append((int(seq), episode["estado"]))
        else:
            excluded[source] += 1
    return selected, dict(excluded)


def capture(snapshot_path, wallet, bars):
    raw = snapshot_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SNAPSHOT_SHA:
        raise ValueError("La instantánea privada difiere del corte registrado")
    snapshot = json.loads(raw)
    cutoff = ledger.seconds(snapshot["corte_utc"])
    if len(snapshot["recibos_normalizados"]) != 218:
        raise ValueError("Recuento de recibos inesperado")
    with closing(ro(wallet)) as db, closing(ro(bars)) as tape:
        db.execute("BEGIN")
        tape.execute("BEGIN")
        reference = ledger.episodes(snapshot, ledger.metadata(db, snapshot))
        selected, excluded = first_receipts(reference["episodios"])
        cases = []
        for seq, status in selected:
            entry = db.execute("SELECT at, market_key, side, receipt FROM market_fills WHERE rowid=?", (seq,)).fetchone()
            if entry["side"] != "buy":
                raise ValueError("El episodio no abrió con una compra")
            receipt = json.loads(entry["receipt"])
            retained = {k: receipt[k] for k in ("at", "side", "source", "market_key", "native_book", "fx_book", "quote_currency") if k in receipt}
            marks = {}
            for h in HORIZONS:
                target = grid_close(entry["at"], h)
                args = (entry["market_key"], target, cutoff)
                price = tape.execute("SELECT close_price,known FROM bars WHERE market=? AND close_at=? AND known<=?", args).fetchone()
                activity = tape.execute("SELECT close_price,known,traded FROM bar_activity WHERE market=? AND close_at=? AND known<=?", args).fetchone()
                marks[str(h)] = {"target": target, "bar": dict(price) if price else None, "activity": dict(activity) if activity else None}
            cases.append({"sequence": seq, "estado": status, "at": entry["at"], "market": entry["market_key"],
                          "receipt": retained, "marks": marks})
    return {"snapshot_sha256": SNAPSHOT_SHA, "corte_utc": snapshot["corte_utc"], "episodios": len(reference["episodios"]),
            "aperturas_excluidas": excluded, "cases": cases}


def analyze(data):
    if data["snapshot_sha256"] != SNAPSHOT_SHA:
        raise ValueError("El justificante tiene otro corte")
    cutoff = ledger.seconds(data["corte_utc"])
    cases = data["cases"]
    if (len({c["sequence"] for c in cases}) != len(cases)
            or len(cases) + sum(data["aperturas_excluidas"].values()) != data["episodios"]):
        raise ValueError("El conjunto de aperturas no concilia")
    results = {}
    for h in HORIZONS:
        groups = {k: [] for k in QUALIFIED}
        counts = Counter()
        for c in cases:
            mark = c["marks"][str(h)]
            expected = grid_close(c["at"], h)
            if mark["target"] != expected:
                raise ValueError("La barra no tiene el cierre registrado")
            reason, move = classify(native_mid(c), expected, cutoff, mark["bar"], mark["activity"])
            counts[reason] += 1
            if move is not None:
                groups[reason].append(move)
        results[str(h)] = {
            "cobertura": dict(sorted(counts.items())),
            "movimientos_pct": {g: {"n": len(moves), "negativos": sum(m < 0 for m in moves),
                                    "sin_cambio": sum(m == 0 for m in moves), "positivos": sum(m > 0 for m in moves),
                                    "mediana": float(round(median(moves), 6)) if moves else None}
                                 for g, moves in groups.items()},
        }
    return {k: v for k, v in data.items() if k != "cases"} | {
        "aperturas_ampliadas": len(cases), "por_estado": dict(Counter(c["estado"] for c in cases)),
        "justificantes_sha256": digest(data), "horizontes_minutos": results}


def qualified_book(case, record, cutoff):
    start = case["at"] + 900
    try:
        expected = routes("@" + case["market"], case["receipt"])
        if routes("@" + case["market"], record) != expected:
            return None
        book = record["native_book"]
        when = book["received_at"]
        if not (start <= when <= start + 60 and when <= record["recorded_at"] <= cutoff):
            return None
        quantities = [Decimal(str(book[k])) for k in ("ask_size", "bid_size")]
        if not all(q.is_finite() and q > 0 for q in quantities):
            return None
        mid = provenance(book, when)
        if mid is None or provenance(book, record["recorded_at"]) is None:
            return None
        return when, mid
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None


def ledger_books(db, case, cutoff):
    # Anything archived after the last admissible reception plus sixty seconds
    # could not have been current when archived.
    low, high = case["at"] + 900, min(cutoff, case["at"] + 1020)
    if high < low:
        return []
    records = []
    for source, query, key in (
        ("valoracion", """SELECT recorded_at,source,native_book,fx_book FROM market_valuation_receipts
                           WHERE wallet_asset=? AND market_key=? AND recorded_at BETWEEN ? AND ?""",
         ("@" + case["market"], case["market"])),
        ("marca", """SELECT recorded_at,source,native_book,fx_book FROM market_mark_history
                      WHERE wallet_asset=? AND recorded_at BETWEEN ? AND ?""", ("@" + case["market"],)),
        ("ejecucion", """SELECT at,json_extract(receipt,'$.source'),json_extract(receipt,'$.native_book'),
                          json_extract(receipt,'$.fx_book') FROM market_fills
                          WHERE market_key=? AND json_extract(receipt,'$.market_key')=market_key
                          AND at BETWEEN ? AND ?""", (case["market"],)),
    ):
        for at, route, book, fx in db.execute(query, (*key, low, high)):
            records.append({"journal": source, "recorded_at": at, "source": route,
                            "native_book": json.loads(book or "null"), "fx_book": json.loads(fx or "null")})
    return records


def bbo_evidence(wallet, data):
    if digest(data) != ENTRY_EVIDENCE_SHA:
        raise ValueError("Aperturas distintas del expediente privado del estudio")
    cutoff = ledger.seconds(data["corte_utc"])
    with closing(ro(wallet)) as db:
        db.execute("BEGIN")
        samples = [[case["sequence"], sorted(ledger_books(db, case, cutoff), key=digest)] for case in data["cases"]]
    return {"kind": "libros_nativos_900_960", "entries": data, "samples": samples}


def bbo_coverage(evidence):
    data, archived = evidence["entries"], evidence["samples"]
    if digest(data) != ENTRY_EVIDENCE_SHA:
        raise ValueError("Aperturas distintas del expediente privado del estudio")
    cutoff = ledger.seconds(data["corte_utc"])
    admitted, sources = [], Counter()
    moves, delays = [], []
    dated_exchanges = {"kraken", "gate"}
    dated_cases = 0
    dated_moves = []
    conflicts = 0
    for case, (sequence, raw) in zip(data["cases"], archived, strict=True):
        if case["sequence"] != sequence:
            raise ValueError("Las aperturas y sus justificantes no coinciden")
        documented_clock = case["market"].split(":", 1)[0] in dated_exchanges
        dated_cases += documented_clock
        seen = []
        for record in raw:
            observation = qualified_book(case, record, cutoff)
            if observation:
                seen.append(observation)
                sources[record["journal"]] += 1
        start_mid = native_mid(case)
        if not seen or start_mid is None:
            continue
        first = min(when for when, _ in seen)
        mids = {mid for when, mid in seen if when == first}
        if len(mids) != 1:
            conflicts += 1
            continue
        last_mid = mids.pop()
        moves.append(100 * (last_mid / start_mid - 1))
        if documented_clock:
            dated_moves.append(moves[-1])
        delays.append(first - case["at"])
        admitted.append([case["sequence"], first, str(last_mid)])
    return {"aperturas": len(archived), "con_marca": len(moves), "sin_marca": len(archived) - len(moves),
            "reloj_de_libro_documentado": {
                "plazas": sorted(dated_exchanges), "aperturas": dated_cases, "con_marca": len(dated_moves),
                "negativos": sum(v < 0 for v in dated_moves), "sin_cambio": sum(v == 0 for v in dated_moves),
                "positivos": sum(v > 0 for v in dated_moves),
                "mediana_pct": float(round(median(dated_moves), 6)) if dated_moves else None},
            "conflictos_en_primera_recepcion": conflicts, "registros_validos_antes_de_deduplicar": dict(sources),
            "negativos": sum(v < 0 for v in moves), "sin_cambio": sum(v == 0 for v in moves),
            "positivos": sum(v > 0 for v in moves), "mediana_pct": float(round(median(moves), 6)) if moves else None,
            "segundos_desde_compra_min_max": [min(delays), max(delays)] if delays else None,
            "evidencia_sha256": digest(archived), "seleccion_sha256": digest(admitted)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", type=Path)
    source.add_argument("--evidence", type=Path)
    parser.add_argument("--wallet", type=Path)
    parser.add_argument("--bars", type=Path)
    parser.add_argument("--private-output", type=Path)
    parser.add_argument("--bbo", action="store_true", help="Comprobar el minuto posterior a quince minutos en los diarios de libros")
    args = parser.parse_args()
    if args.snapshot:
        if not (args.wallet and args.bars):
            parser.error("--snapshot requiere --wallet y --bars")
        data = capture(args.snapshot, args.wallet, args.bars)
    else:
        data = json.loads(args.evidence.read_bytes())
    if args.bbo and data.get("kind") != "libros_nativos_900_960":
        if not args.wallet:
            parser.error("--bbo requiere --wallet o los justificantes de esos libros")
        data = bbo_evidence(args.wallet, data)
    report = bbo_coverage(data) if data.get("kind") == "libros_nativos_900_960" else analyze(data)
    if args.private_output:
        with args.private_output.open("x", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
    print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
