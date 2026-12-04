"""Prospective CHF triangular paper observation on Kraken's public spot books."""

import argparse
import gzip
import hashlib
import json
import os
import sqlite3
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_UP
from decimal import Decimal as D
from itertools import permutations
from pathlib import Path
from urllib.request import Request, build_opener

from backend.authority import exclusive
from paper_trading.v2_market import Book, FixedEndpoint, stamp

ASSET_PAIRS = "https://api.kraken.com/0/public/AssetPairs"
WS = "wss://ws.kraken.com/v2"
SPAIN_CATALOG = ASSET_PAIRS + "?country_code=ES"
FEE_SCHEDULE = "https://www.kraken.com/pro/fees"
FEE_DATE = "2026-12-03"
FIAT = frozenset({"CHF", "USD", "EUR", "GBP", "AUD", "CAD", "JPY"})
INITIAL_CHF = D(10000)
STAKES = (100, 1000, 10000)
FEE, SLIP = D(".004"), D(".0005")
MAX_AGE = 5
MAX_SKEW = 3


def canonical(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    ).encode()


def catalogue(timeout, endpoint=ASSET_PAIRS):
    req = Request(
        endpoint, headers={"User-Agent": "Qunbit CHF triangle paper research"}
    )
    with build_opener(FixedEndpoint()).open(req, timeout=timeout) as response:
        raw = response.read(4_000_001)
    if len(raw) > 4_000_000:
        raise ValueError("Catálogo demasiado grande")
    payload = json.loads(raw)
    if payload["error"]:
        raise ValueError("Catálogo no disponible")
    return payload["result"]


def route_universe(raw):
    pairs, lookup = {}, {}
    for pair_id, row in raw.items():
        name = row.get("wsname", "")
        if (
            name.count("/") != 1
            or row.get("status") != "online"
            or row.get("lot_multiplier") != 1
        ):
            continue
        if not (row.get("ordermin") and row.get("costmin")):
            continue
        base, quote = ("BTC" if s == "XBT" else s for s in name.split("/"))
        symbol = base + "/" + quote
        if symbol in pairs or (quote, base) in lookup:
            raise ValueError("Identidad ambigua de un mercado")
        if min(D(row["ordermin"]), D(row["costmin"])) <= 0:
            continue
        pairs[symbol] = {
            "id": pair_id,
            "base": base,
            "quote": quote,
            "minimum": str(row["ordermin"]),
            "min_quote": str(row["costmin"]),
            "lot_decimals": int(row["lot_decimals"]),
            "cost_decimals": int(row["cost_decimals"]),
        }
        lookup[base, quote] = symbol
    neighbors = set()
    for b, q in lookup:
        if b == "CHF":
            neighbors.add(q)
        if q == "CHF":
            neighbors.add(b)
    paths = []
    for x, y in permutations(sorted(neighbors), 2):
        legs = []
        for start, finish in (("CHF", x), (x, y), (y, "CHF")):
            sym = lookup.get((start, finish)) or lookup.get((finish, start))
            if not sym:
                break
            legs.append((sym, "sell" if pairs[sym]["base"] == start else "buy"))
        if len(legs) == 3:
            paths.append({"currencies": ["CHF", x, y, "CHF"], "legs": legs})
    use = {s for p in paths for s, _ in p["legs"]}
    return {s: pairs[s] for s in sorted(use)}, paths


def capture(symbols, deadline):
    from websockets.sync.client import connect

    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Plazo agotado")
    begin = time.time()
    books = {}
    with connect(
        WS,
        open_timeout=min(4, left),
        close_timeout=0.3,
        max_size=500000,
        ping_interval=None,
    ) as conn:
        conn.send(
            json.dumps(
                {
                    "method": "subscribe",
                    "params": {
                        "channel": "ticker",
                        "symbol": list(symbols),
                        "event_trigger": "bbo",
                        "snapshot": True,
                    },
                }
            )
        )
        while len(books) < len(symbols):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                frame = json.loads(conn.recv(timeout=left), parse_float=D)
            except TimeoutError:
                break
            if frame.get("channel") != "ticker":
                continue
            received = time.time()
            for row in frame.get("data", []):
                symbol = row["symbol"]
                if symbol not in symbols:
                    continue
                clock = datetime.fromisoformat(row["timestamp"])
                if clock.utcoffset() is None:
                    continue
                ts = clock.timestamp()
                if symbol in books and ts < books[symbol]["bid_at"]:
                    continue
                book = Book(
                    *(D(row[k]) for k in ("bid", "ask", "bid_qty", "ask_qty")),
                    ts,
                    ts,
                    received,
                )
                books[symbol] = book.record()
    # The local HP currently differs from the venue clock by fractions of a second.
    # Wait until exchange timestamps are in the past; never accept a future event.
    if books:
        wait = max(b["bid_at"] for b in books.values()) - time.time() + 0.01
        if wait > 0:
            time.sleep(max(0, min(wait, 0.75, deadline - time.monotonic())))
    return {"start": begin, "at": time.time(), "books": books}


def evaluate(path, pairs, batch, stake, *, fees_bp=None, slip=SLIP):
    books = batch["books"]
    if any(s not in books for s, _ in path["legs"]):
        return None, "libro_ausente"
    ts = [
        books[s][touch + "_at"] for s, side in path["legs"] for touch in ("bid", "ask")
    ]
    times = [books[s]["received_at"] for s, _ in path["legs"]]
    if (
        min(times) < batch["start"]
        or min(ts + times) < batch["at"] - MAX_AGE
        or max(ts + times) > batch["at"]
    ):
        return None, "libro_fuera_de_fecha"
    if max(ts) - min(ts) > MAX_SKEW:
        return None, "desfase_entre_piernas"
    amt, residual = D(stake), D(0)
    legs = []
    for i, (sym, side) in enumerate(path["legs"]):
        p, b = pairs[sym], books[sym]
        fee = FEE if fees_bp is None else D(fees_bp[sym]) / 10000
        unit, quote = D(1).scaleb(-p["lot_decimals"]), D(1).scaleb(-p["cost_decimals"])
        buying = side == "buy"
        touch = D(b["ask" if buying else "bid"])
        price = touch * (1 + slip if buying else 1 - slip)
        if buying:
            qty = (amt / (price * (1 + fee))).quantize(unit, rounding=ROUND_DOWN)
            # Round the actual quote debit against us, including the fee.
            paid = (qty * price * (1 + fee)).quantize(quote, rounding=ROUND_UP)
            if paid > amt:
                # A partially spent intermediate amount may have more precision than this market.
                qty = (
                    amt.quantize(quote, rounding=ROUND_DOWN) / (price * (1 + fee))
                ).quantize(unit, rounding=ROUND_DOWN)
                paid = (qty * price * (1 + fee)).quantize(quote, rounding=ROUND_UP)
            returned = qty
        else:
            qty = amt.quantize(unit, rounding=ROUND_DOWN)
            paid = qty
            returned = (qty * price * (1 - fee)).quantize(quote, rounding=ROUND_DOWN)
        if qty < D(p["minimum"]) or qty * min(touch, price) < D(p["min_quote"]):
            return None, "minimo_de_plaza"
        if qty > D(b["ask_size" if buying else "bid_size"]):
            return None, "profundidad_insuficiente"
        if paid > amt or paid <= 0 or returned <= 0:
            return None, "saldo_o_redondeo"
        if i == 0:
            residual = amt - paid
        legs.append(
            {
                "symbol": sym,
                "side": side,
                "base_units": str(qty),
                "touch": str(touch),
                "price": str(price),
                "input": str(amt),
                "debited": str(paid),
                "received": str(returned),
            }
        )
        amt = returned
    final = (amt + residual).quantize(D(".01"), rounding=ROUND_DOWN)
    return {
        "route": path["currencies"],
        "stake_chf": stake,
        "end_chf": str(final),
        "margin_chf": str(final - D(stake)),
        "legs": legs,
    }, None


def analyze(pairs, paths, first, second, *, fees_bp=None, slip=SLIP, study=False):
    if second["start"] <= first["at"]:
        raise ValueError(
            "Las dos observaciones deben proceder de sesiones consecutivas e independientes"
        )
    reasons = Counter()
    candidates = []
    best = None
    qualified_first = 0
    double_depth = 0
    verified_sizes = Counter()
    for p in paths:
        for stake in STAKES:
            a, r = evaluate(p, pairs, first, stake, fees_bp=fees_bp, slip=slip)
            if r:
                reasons["primera_" + r] += 1
                continue
            qualified_first += 1
            b, r = evaluate(p, pairs, second, stake, fees_bp=fees_bp, slip=slip)
            if r:
                reasons["segunda_" + r] += 1
                continue
            double_depth += 1
            if any(
                second["books"][s]["bid_at"] <= first["books"][s]["bid_at"]
                for s, _ in p["legs"]
            ):
                reasons["sin_actualizacion_independiente_en_tres_piernas"] += 1
                continue
            floor = min(D(a["margin_chf"]), D(b["margin_chf"]))
            result = {"first": a, "second": b, "margin_chf": str(floor)}
            if study or floor > 0:
                adverse = {**second, "books": dict(second["books"])}
                for sym, side in p["legs"]:
                    touch = "ask" if side == "buy" else "bid"
                    size = touch + "_size"
                    old, new = first["books"][sym], second["books"][sym]
                    adverse["books"][sym] = {
                        **new,
                        touch: str(
                            (max if side == "buy" else min)(
                                D(old[touch]), D(new[touch])
                            )
                        ),
                        size: str(min(D(old[size]), D(new[size]))),
                    }
                bounded, reason = evaluate(p, pairs, adverse, stake, fees_bp=fees_bp, slip=slip)
                if reason or (not study and D(bounded["margin_chf"]) <= 0):
                    reasons["margen_no_resiste_peor_pierna"] += 1
                    continue
                result["margin_chf"] = str(min(floor, D(bounded["margin_chf"])))
                result["worst_by_leg"] = bounded
            verified_sizes[str(stake)] += 1
            if D(result["margin_chf"]) > 0:
                candidates.append(result)
            else:
                reasons["sin_margen_neto"] += 1
            if best is None or D(result["margin_chf"]) / D(stake) > D(
                best["margin_chf"]
            ) / D(best["first"]["stake_chf"]):
                best = result
    candidates.sort(key=lambda r: D(r["margin_chf"]), reverse=True)
    summary = {
        "routes": len(paths),
        "route_sizes": len(paths) * len(STAKES),
        "first_with_depth": qualified_first,
        "both_with_depth": double_depth,
        "confirmed_complete": reasons["sin_margen_neto"]
        + reasons["margen_no_resiste_peor_pierna"]
        + len(candidates),
        "positive_routes_sizes": len(candidates),
        "reasons": dict(reasons),
        "best": best,
    }
    if study:
        summary["verified_by_stake"] = dict(verified_sizes)
    return summary, candidates


def spain_catalog(timeout):
    """Official regional listing fetched before the two independent book snapshots."""
    meta = {"source": SPAIN_CATALOG, "fee_source": FEE_SCHEDULE, "fee_schedule_asof": FEE_DATE}
    try:
        raw = catalogue(timeout, SPAIN_CATALOG)
        pairs, _ = route_universe(raw)
    except (OSError, ValueError, KeyError, TypeError):
        return {**meta, "status": "regional_catalog_unavailable", "observed_at": time.time()}
    return {**meta, "status": "available", "observed_at": time.time(),
            "catalog_count": len(raw), "pairs": pairs}


def spain_scenario(catalog, evidence, *, retrospective=False, zero_cost=False):
    """Fixed published tier, no account-specific benefits; one scenario without a ledger."""
    result = {"status": catalog["status"], "scope": "Spain", "account_credit": False,
              "retrospective": retrospective, "fees_asof": FEE_DATE, "fee_source": FEE_SCHEDULE}
    if catalog["status"] != "available":
        return result
    if not retrospective and not 0 <= evidence["first"]["start"] - catalog["observed_at"] <= MAX_AGE:
        return {**result, "status": "regional_catalog_out_of_date"}
    if (catalog.get("source") != SPAIN_CATALOG or catalog.get("fee_schedule_asof") != FEE_DATE
            or catalog.get("fee_source") != FEE_SCHEDULE):
        raise ValueError("Fuentes regionales o versión tarifaria incompatibles")
    fees = {}
    pairs = {}
    for symbol, row in catalog["pairs"].items():
        original = evidence["catalog_pairs"].get(symbol)
        if not original or any(original[key] != row[key] for key in ("id", "base", "quote")):
            continue
        base, quote = row["base"], row["quote"]
        if base in ("BTC", "ETH"):
            rate = 80
        elif (base in FIAT and quote in FIAT) or base in ("USDC", "USDT"):
            rate = 20
        else:
            continue
        fees[symbol] = 0 if zero_cost else rate
        pairs[symbol] = row
    paths = [p for p in evidence["routes"] if all(s in pairs for s, _ in p["legs"])]
    slip = D(0) if zero_cost else SLIP
    summary, _ = analyze(pairs, paths, evidence["first"], evidence["second"],
                         fees_bp=fees, slip=slip, study=True)
    return {**result, "fees_bp": fees, "slippage_bp": int(slip * 10000),
            "summary": summary}


def observe(seconds, *, regional=False):
    end = time.monotonic() + seconds
    if regional:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(spain_catalog, min(3, seconds))
            raw = catalogue(min(4, seconds))
            es = future.result()
    else:
        raw = catalogue(min(4, seconds))
    pairs, paths = route_universe(raw)
    if not paths:
        raise ValueError("Sin triángulos CHF verificables")
    first = capture(pairs, min(end, time.monotonic() + 4))
    if end - time.monotonic() < 1:
        raise TimeoutError("Sin margen para la segunda observación")
    time.sleep(0.8)
    second = capture(pairs, end)
    summary, _ = analyze(pairs, paths, first, second)
    evidence = {
        "version": 1,
        "venue": "Kraken spot",
        "catalog_source": ASSET_PAIRS,
        "book_source": WS,
        "catalog_at_count": len(raw),
        "catalog_pairs": pairs,
        "routes": paths,
        "fee_bp": 40,
        "slippage_bp": 5,
        "max_quote_age_seconds": MAX_AGE,
        "max_timestamp_skew_seconds": MAX_SKEW,
        "first": first,
        "second": second,
        "summary": summary,
    }
    if regional:
        return evidence, {"catalog": es, "result": spain_scenario(es, evidence)}
    return evidence


def persist(dbpath, evidence, *, spain=None):
    verified, candidates = analyze(
        evidence["catalog_pairs"],
        evidence["routes"],
        evidence["first"],
        evidence["second"],
    )
    if verified != evidence["summary"]:
        raise ValueError("El resumen no coincide con los libros del recibo")
    if spain is not None and spain["result"] != spain_scenario(spain["catalog"], evidence):
        raise ValueError("El escenario regional no coincide con las puntas y tarifas")
    dbpath.parent.mkdir(parents=True, exist_ok=True)
    raw = canonical(evidence)
    key = hashlib.sha256(raw).hexdigest()
    with closing(sqlite3.connect(dbpath, timeout=10)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS observations(id TEXT PRIMARY KEY,at REAL NOT NULL,summary TEXT NOT NULL,evidence BLOB);
            CREATE TABLE IF NOT EXISTS credits(id TEXT PRIMARY KEY,margin TEXT NOT NULL,receipt TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS consumed(symbol TEXT,side TEXT,touch TEXT,PRIMARY KEY(symbol,side,touch)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS spain_scenarios(id TEXT PRIMARY KEY,scenario BLOB NOT NULL,positive INTEGER NOT NULL);
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if spain is not None:
                scenario = canonical(spain)
                saved = db.execute("SELECT scenario FROM spain_scenarios WHERE id=?", (key,)).fetchone()
                if saved and zlib.decompress(saved[0]) != scenario:
                    raise ValueError("Ya existe otro escenario para esta observación")
                if not saved:
                    positive = bool(spain["result"].get("summary", {}).get("positive_routes_sizes"))
                    db.execute("INSERT INTO spain_scenarios VALUES(?,?,?)",
                               (key, zlib.compress(scenario), positive))
            prev = db.execute(
                "SELECT summary FROM observations WHERE id=?", (key,)
            ).fetchone()
            if prev:
                return json.loads(prev[0])
            balance = INITIAL_CHF + sum(
                D(r[0]) for r in db.execute("SELECT margin FROM credits")
            )
            credit = D(0)
            for trade in candidates:
                if trade["first"]["stake_chf"] > balance:
                    continue
                levels = {
                    (leg["symbol"], leg["side"], str(D(leg["touch"]).normalize()))
                    for batch in ("first", "second")
                    for leg in trade[batch]["legs"]
                }
                if any(
                    db.execute(
                        "SELECT 1 FROM consumed WHERE symbol=? AND side=? AND touch=?",
                        l,
                    ).fetchone()
                    for l in levels
                ):
                    continue
                credit = D(trade["margin_chf"])
                db.executemany("INSERT INTO consumed VALUES(?,?,?)", levels)
                db.execute(
                    "INSERT INTO credits VALUES(?,?,?)",
                    (key, str(credit), canonical(trade).decode()),
                )
                break
            summary = dict(
                evidence["summary"],
                receipt_sha256=key,
                credit_paper_chf=str(credit),
                balance_paper_chf=str(balance + credit),
                received_at=stamp(evidence["second"]["at"]),
            )
            db.execute(
                "INSERT INTO observations VALUES(?,?,?,?)",
                (
                    key,
                    evidence["second"]["at"],
                    canonical(summary).decode(),
                    zlib.compress(raw),
                ),
            )
            db.execute(
                """UPDATE observations SET evidence=NULL WHERE evidence IS NOT NULL AND at<?
                   AND id NOT IN (SELECT id FROM credits)
                   AND id NOT IN (SELECT id FROM spain_scenarios WHERE positive=1)""",
                (evidence["second"]["at"] - 7 * 86400,),
            )
            return summary


def watch(args, stop):
    from websockets.exceptions import WebSocketException

    while not stop.exists():
        try:
            evidence, region = observe(args.seconds, regional=True)
            result = persist(args.db, evidence, spain=region)
            if args.receipt:
                args.receipt.parent.mkdir(parents=True, exist_ok=True)
                dest = args.receipt.with_name(args.receipt.name + ".tmp")
                dest.write_bytes(
                    canonical({"evidence": evidence, "journal": result, "spain": region,
                               "spain_sha256": hashlib.sha256(canonical(region)).hexdigest()}) + b"\n"
                )
                dest.replace(args.receipt)
            metrics = {k: v for k, v in result.items() if k != "best"}
            scenario = region["result"]
            detail = scenario.get("summary", {})
            metrics["spain"] = {"status": scenario["status"],
                                "verified_by_stake": detail.get("verified_by_stake", {}),
                                "positive_theoretical": detail.get("positive_routes_sizes"),
                                "best_margin_chf": (detail.get("best") or {}).get("margin_chf")}
            print(json.dumps(metrics, ensure_ascii=True), flush=True)
        except (ValueError, OSError, sqlite3.Error, WebSocketException) as e:
            if not args.interval:
                raise
            print(type(e).__name__, flush=True)
        if not args.interval:
            return
        until = time.monotonic() + args.interval
        while time.monotonic() < until and not stop.exists():
            time.sleep(min(0.5, max(0, until - time.monotonic())))


def replay_spain(dbpath, reference):
    """Verify archived hashes and replay a fixed regional counterfactual, without writes."""
    end = datetime.fromisoformat(reference["cutoff_utc"])
    if end.utcoffset() is None:
        raise ValueError("El corte requiere huso horario")
    cutoff = end.timestamp()
    result = {}

    def count(name, summary, key, at):
        group = result.setdefault(name, {"evaluated": 0, "depth_both": 0, "confirmed": 0,
                                         "positive": 0, "verified_by_stake": Counter(), "best": None})
        group["evaluated"] += summary["route_sizes"]
        group["depth_both"] += summary["both_with_depth"]
        group["confirmed"] += summary["confirmed_complete"]
        group["positive"] += summary["positive_routes_sizes"]
        group["verified_by_stake"].update(summary.get("verified_by_stake", {}))
        best = summary["best"]
        if not best:
            return
        stake = best["first"]["stake_chf"]
        margin = D(best["margin_chf"])
        ratio = margin * 10000 / D(stake)
        if not group["best"] or ratio > D(group["best"]["return_bp"]):
            group["best"] = {"return_bp": str(ratio), "margin_chf": str(margin), "stake_chf": stake,
                             "route": best["first"]["route"], "observed_at": stamp(at), "receipt": key}

    if dbpath.suffix == ".gz":
        packed = dbpath.read_bytes()
        if hashlib.sha256(packed).hexdigest() != reference.get("archive_sha256"):
            raise ValueError("Huella del archivo público incorrecta")
        connection = sqlite3.connect(":memory:")
    else:
        connection = sqlite3.connect(dbpath.resolve().as_uri() + "?mode=ro", uri=True)
    with closing(connection) as db:
        if dbpath.suffix == ".gz":
            db.deserialize(gzip.decompress(packed))
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        n = 0
        sequence = hashlib.sha256()
        start = last = None
        for key, at, raw, recorded in db.execute(
            "SELECT id,at,evidence,summary FROM observations WHERE at<=? ORDER BY at,id", (cutoff,)
        ):
            if not raw:
                raise ValueError("Falta un recibo íntegro dentro del corte")
            data = zlib.decompress(raw)
            if hashlib.sha256(data).hexdigest() != key:
                raise ValueError("Huella del recibo inválida")
            e = json.loads(data)
            original, _ = analyze(e["catalog_pairs"], e["routes"], e["first"], e["second"])
            journal = json.loads(recorded)
            if original != e["summary"] or any(journal[k] != v for k, v in original.items()):
                raise ValueError("El diario histórico no coincide con los libros")
            count("archived_global", original, key, at)
            for name, zero in [("spain_tier1", False), ("spain_zero_cost_control", True)]:
                s = spain_scenario(reference["catalog"], e, retrospective=True, zero_cost=zero)
                count(name, s["summary"], key, at)
            n += 1
            start = at if start is None else start
            last = at
            sequence.update(bytes.fromhex(key))
        margins = [D(row[0]) for row in db.execute(
            "SELECT margin FROM credits JOIN observations USING(id) WHERE observations.at<=?", (cutoff,))]
    if not n:
        raise ValueError("Sin observaciones dentro del corte solicitado")
    return {"observations": n, "first_utc": stamp(start), "last_utc": stamp(last),
            "receipt_sequence_sha256": sequence.hexdigest(),
            "archived_global_credits": len(margins),
            "archived_research_balance_chf": str(INITIAL_CHF + sum(margins)), "scenarios": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/triangle-watch.sqlite3"))
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--replay-spain", type=Path,
                        help="Verify a published triangular audit against the local read-only journal.")
    parser.add_argument(
        "--seconds", type=int, default=12, choices=range(5, 31), metavar="5..30"
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=0,
        help="Seconds between observations, 0 runs once",
    )
    parser.add_argument(
        "--stop",
        action="store_true",
        help="Request a clean stop after the current observation",
    )
    args = parser.parse_args()
    if args.replay_spain:
        reference = json.loads(args.replay_spain.read_text(encoding="utf-8"))
        result = replay_spain(args.db, reference)
        if result != reference["results"]:
            raise SystemExit("La réplica no coincide con la auditoría de referencia")
        print(json.dumps(result, ensure_ascii=True))
        return
    if args.interval and args.interval < 30:
        parser.error("--interval requiere al menos 30 segundos")
    db = args.db.resolve()
    runtime = db.with_name(db.name + ".run")
    stop, pid = runtime / "stop", runtime / "observer.pid"
    if args.stop:
        if pid.exists():
            stop.touch()
        return
    with exclusive(runtime):
        stop.unlink(missing_ok=True)
        pid.write_text(str(os.getpid()), encoding="ascii")
        try:
            watch(args, stop)
        finally:
            pid.unlink(missing_ok=True)
            stop.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
