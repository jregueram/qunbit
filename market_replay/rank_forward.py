"""Hourly prospective top-ten rank experiment. Private research journal only."""

import argparse
import gzip
import hashlib
import json
import math
import os
import sqlite3
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D
from pathlib import Path

from backend.authority import exclusive
from backend.market_sources import URLS, catalogue
from backend.markets import MarketUniverse, market_status
from paper_trading.entry_fees import describe, entry_reserve
from paper_trading.v2_market import stamp

PROTOCOL = "rank-spot-CHF-v1"
STAKE, CAPITAL, HORIZON = D(100), D(1000), 3600
SLIP = D(".0005")
ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "docs" / "RANK_FORWARD.md"


def canonical(obj):
    return json.dumps(
        obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def fingerprint(blob):
    return hashlib.sha256(blob).hexdigest()


def selection(path, clock=time.time):
    # Rank the exact persisted generation without consulting newer counters/other services.
    blob = path.read_bytes()
    data = json.loads(gzip.decompress(blob))
    if data["schema"] != 1:
        raise ValueError("Formato de universo desconocido")
    now = clock()
    universe = object.__new__(MarketUniverse)
    universe.clock, universe.venues = lambda: now, data["venues"]
    universe._index()
    records = [
        r
        for r in universe.rows
        if r["venue"] in URLS
        and market_status(r, now) != "stale"
        and isinstance(r.get("rank_bps"), (int, float))
        and math.isfinite(r["rank_bps"])
        and 0 <= now - r["source_at"] <= 90
        and r["received_at"] <= now < r["expires_at"]
    ]
    if not records:
        return None
    defs = (
        "venue",
        "market_id",
        "market_key",
        "base",
        "quote",
        "name",
        "asset_class",
        "rank_bps",
        "score_bps",
        "sell_score_bps",
        "status",
        "research_signal",
        "veto",
        "source_at",
        "received_at",
        "expires_at",
        "input_hash",
    )
    chosen = [{k: r.get(k) for k in defs} for r in records[:10]]
    coverage = [
        [r["market_key"], r["base"], r["rank_bps"], r["status"], r.get("input_hash")]
        for r in records
    ]
    all_pairs = {
        (r["base"], r["quote"]): r
        for r in universe.by_key.values()
        if r["venue"] == "kraken"
    }
    needed = {r["quote"] for r in chosen} | {"BTC"}
    controls = {
        base: {k: all_pairs[base, "CHF"].get(k) for k in defs}
        for base in sorted(needed)
        if (base, "CHF") in all_pairs
    }
    return {
        "protocol": PROTOCOL,
        "protocol_sha256": fingerprint(RULES.read_bytes()),
        "snapshot_sha256": fingerprint(blob),
        "observed_at": now,
        "reserve_entry_fees": data.get("reserve_entry_fees"),
        "snapshot_batches": data["batches"],
        "ranked_spot_assets": len(records),
        "spot_product_count": sum(len(data["venues"].get(v, {})) for v in URLS),
        "selection": chosen,
        "control_and_fx": controls,
    }, coverage


def terms(row):
    from paper_trading.market_orders import IDENTIFIER, request_json

    venue, symbol = row["venue"], row["market_id"]
    if venue not in URLS or not IDENTIFIER.fullmatch(symbol):
        raise ValueError("Identidad de plaza inválida")
    url = URLS[venue][0]
    if venue == "gate":
        payload = [request_json(url + "/" + symbol, {})]
    elif venue == "mexc":
        payload = request_json(url, {"symbol": symbol})
        symbol_rules = next(
            (r for r in payload["symbols"] if r.get("symbol") == symbol), {}
        )
        if "MARKET" not in symbol_rules.get("orderTypes", ()):
            raise Missing("tipo_de_orden_mercado_no_publicado")
    else:
        payload = request_json(url, {"pair": symbol})
    rule = catalogue(venue, payload)[symbol]
    if any(rule[k] != row[k] for k in ("market_key", "base", "quote")):
        raise ValueError("La identidad actual difiere de la selección")
    charges = entry_reserve(rule, settlement=rule["quote"])
    return {k: rule.get(k) for k in ("quantity_step", "min_quantity", "min_quote")} | {
        "fee_bps": str(charges[0][0]),
        "cost_basis": describe(charges),
        "observed_at": time.time(),
        "catalog_source": url,
        "market_key": rule["market_key"],
    }


def products(plan):
    return {
        r["market_key"]: r
        for r in [*plan["selection"], *plan["control_and_fx"].values()]
    }


def collect(rows, phase, fetch_terms=terms, fetch_book=None):
    from market_replay.episode_bbo_forward import public_book
    from paper_trading.market_orders import market_book

    def one(row):
        result = {}
        try:
            result["rules"] = fetch_terms(row)
            venue, symbol = row["venue"], row["market_id"]
            if fetch_book is None and venue == "kraken":
                # The canonical AssetPairs key must also be the only Depth response key.
                book = public_book(venue, symbol)
                result["kraken_depth_pair"] = symbol
            else:
                book = (fetch_book or market_book)(venue, symbol)
            result["book"] = book.record()
        except (
            ValueError,
            KeyError,
            TypeError,
            OSError,
            ArithmeticError,
            IndexError,
        ) as error:
            result["failure"] = type(error).__name__
        return row["market_key"], result

    with ThreadPoolExecutor(max_workers=3) as pool:
        return {
            "phase": phase,
            "sources": dict(pool.map(one, rows.values())),
            "observed_at": time.time(),
        }


def amount_step(x, step, rounding):
    return (x / step).to_integral_value(rounding=rounding) * step


class Missing(ValueError):
    def __init__(self, reason, *, liquidity=None):
        super().__init__(reason)
        self.liquidity = liquidity


def value(row, fx, phase, sample, limit, stake, entry, used):
    buy = phase == "entry"
    touch = "ask" if buy else "bid"
    references = [row] if row["quote"] == "CHF" else [row, fx]
    if None in references:
        raise Missing("cruce_CHF_ausente")
    times, legs = [], []
    now = sample["observed_at"]
    if now > limit + 60:
        raise Missing("ventana_vencida")
    for r in references:
        key = r["market_key"]
        obs = sample["sources"].get(key, {})
        if "book" not in obs or "rules" not in obs:
            raise Missing("sin_libro_o_reglas:" + key)
        b, rule = obs["book"], obs["rules"]
        ts = b[touch + "_at"]
        if not (
            limit < ts <= now
            and limit < b["received_at"] <= now
            and now - min(ts, b["received_at"]) <= 15
            and limit <= rule["observed_at"] <= now
        ):
            raise Missing("libro_caducado_o_previo:" + key)
        if any(not rule.get(k) for k in ("quantity_step", "min_quantity", "min_quote")):
            raise Missing("reglas_incompletas:" + key)
        step, minimum, min_quote = [
            D(str(rule[k])) for k in ("quantity_step", "min_quantity", "min_quote")
        ]
        if min(step, minimum, min_quote) <= 0:
            raise Missing("reglas_no_positivas:" + key)
        p, fee = D(b[touch]), D(rule["fee_bps"]) / 10000
        factor = p * ((1 + SLIP) * (1 + fee) if buy else (1 - SLIP) * (1 - fee))
        times.append(ts)
        legs.append((key, step, minimum, min_quote, p, factor, D(b[touch + "_size"])))
    if max(times) - min(times) > 5:
        raise Missing("desfase_entre_piernas")
    native = legs[0]
    multiplier = legs[-1][5] if len(legs) > 1 else D(1)
    if buy:
        budget = (
            amount_step(stake / multiplier, legs[-1][1], ROUND_FLOOR)
            if len(legs) > 1
            else stake
        )
        units = amount_step(budget / native[5], native[1], ROUND_FLOOR)
    else:
        units = D(entry["units"])
        if units % native[1]:
            raise Missing("lote_modificado")
    nominal = units * native[5]
    amounts = [units]
    if len(legs) > 1:
        converted = amount_step(
            nominal, legs[-1][1], ROUND_CEILING if buy else ROUND_FLOOR
        )
        amounts.append(converted)
        total = converted * multiplier
    else:
        total = nominal
    if buy and total > stake:
        raise Missing("efectivo_insuficiente")
    debits = []
    for (key, step, minimum, min_quote, p, _, size), q in zip(
        legs, amounts, strict=True
    ):
        if q < minimum or q * p < min_quote or q % step:
            raise Missing("minimo_o_lote:" + key)
        # Two captures at the same price never establish additional liquidity.
        level = key + "|" + touch + "|" + str(p.normalize())
        if q + used.get(level, D(0)) > size:
            consumed = used.get(level, D(0))
            raise Missing(
                "profundidad:" + key,
                liquidity={
                    "depth_market_key": key,
                    "book_side": touch,
                    "price": str(p),
                    "offered_units": str(size),
                    "previously_consumed_units": str(consumed),
                    "remaining_units": str(max(D(0), size - consumed)),
                    "required_units": str(q),
                    "leg_sufficient_in_isolation": q <= size,
                },
            )
        debits.append((level, q))
    for level, q in debits:
        used[level] = used.get(level, D(0)) + q
    return {
        "status": "valued",
        "at": now,
        "units": str(units),
        "cash_chf": str(total),
        "cash_residual_chf": str(
            stake - total if buy else D(entry["cash_residual_chf"])
        ),
        "legs": [
            {
                "market_key": l[0],
                "units": str(q),
                "touch": str(l[4]),
                "net_per_unit": str(l[5]),
                "event_at": t,
            }
            for l, q, t in zip(legs, amounts, times, strict=True)
        ],
        "cross_venue": len(legs) > 1 and row["venue"] != "kraken",
    }


def adjudicate(plan, phase, samples, boundary, entries=None, *, on_missing=None):
    entries = entries or {}
    grouped = [("rank" + str(i + 1), r, STAKE) for i, r in enumerate(plan["selection"])]
    grouped.append(("btc", plan["control_and_fx"].get("BTC"), CAPITAL))
    out, used = {}, {}
    if phase == "exit":
        out = {
            key: {"status": "unentered"}
            for key, _, _ in grouped
            if entries.get(key, {}).get("status") != "valued"
        }
    for attempt, sample in enumerate(samples, 1):
        for key, row, stake in grouped:
            if out.get(key, {}).get("status") in ("valued", "unentered"):
                continue
            try:
                if row is None:
                    raise Missing("control_ausente")
                out[key] = value(
                    row,
                    plan["control_and_fx"].get(row["quote"]),
                    phase,
                    sample,
                    boundary,
                    stake,
                    entries.get(key),
                    used.setdefault(key == "btc", {}),
                )
            except Missing as error:
                out[key] = {"status": "missing", "reason": str(error)}
                if on_missing is not None:
                    on_missing(key, attempt, sample["observed_at"], error)
    for key, _, _ in grouped:
        out.setdefault(key, {"status": "missing", "reason": "sin_captura_en_ventana"})
    return out


def performance(plan, entries, exits):
    values, missing = {}, []
    entered, closed, local = 0, 0, 0
    for i in range(10):
        key = "rank" + str(i + 1)
        if entries.get(key, {}).get("status") != "valued":
            values[key] = str(STAKE)
            continue
        entered += 1
        if exits.get(key, {}).get("status") != "valued":
            missing.append(key)
            continue
        closed += 1
        local += not entries[key]["cross_venue"]
        values[key] = str(
            D(exits[key]["cash_chf"]) + D(entries[key]["cash_residual_chf"])
        )
    benchmark = None
    if exits.get("btc", {}).get("status") == "valued":
        benchmark = D(exits["btc"]["cash_chf"]) + D(entries["btc"]["cash_residual_chf"])
    total = sum(map(D, values.values())) if not missing else None
    return {
        "slots": 10,
        "selected": len(plan["selection"]),
        "entries": entered,
        "exits": closed,
        "single_venue_exits": local,
        "missing_exits": missing,
        "unentered_cash_slots": 10 - entered,
        "known_values_chf": values,
        "rank_final_chf": str(total) if total is not None else None,
        "cash_final_chf": str(CAPITAL),
        "btc_final_chf": str(benchmark) if benchmark is not None else None,
        "rank_minus_cash_chf": str(total - CAPITAL) if total is not None else None,
        "rank_minus_btc_chf": str(total - benchmark)
        if total is not None and benchmark is not None
        else None,
    }


def exit_liquidity(plan, entries, samples, boundary, recorded=None):
    """Reconstruct depth in the affected instrument's base units."""
    rejected = {}

    def observe(key, attempt, observed_at, error):
        if error.liquidity is None:
            return
        row = (
            plan["control_and_fx"]["BTC"] if key == "btc"
            else plan["selection"][int(key.removeprefix("rank")) - 1]
        )
        native = error.liquidity["depth_market_key"] == row["market_key"]
        rejected[key] = {
            "selected_market_key": row["market_key"],
            "quantity_currency": row["base"] if native else row["quote"],
            "attempt": attempt,
            "observed_utc": stamp(observed_at),
            **error.liquidity,
        }

    outcomes = adjudicate(plan, "exit", samples, boundary, entries, on_missing=observe)
    if recorded is not None and any(
        recorded.get(key) != outcomes.get(key)
        for key, entry in entries.items() if entry.get("status") == "valued"
    ):
        return {}
    return {
        key: detail for key, detail in rejected.items()
        if outcomes[key].get("reason") == "profundidad:" + detail["depth_market_key"]
    }


def liquidation_coverage(result, entries, exits):
    """Cash already accounted for at maturity, before any unobserved sales."""
    unresolved = result["missing_exits"]
    known_cash = sum((D(v) for v in result["known_values_chf"].values()), D(0))
    for key in unresolved:
        known_cash += D(entries[key]["cash_residual_chf"])
    open_cost = sum((D(entries[key]["cash_chf"]) for key in unresolved), D(0))
    break_even = {}
    for name in ("cash", "btc"):
        target = result[name + "_final_chf"]
        if not unresolved or target is None:
            break_even[name] = None
            continue
        needed = max(D(0), D(target) - known_cash)
        break_even[name] = {
            "net_sale_proceeds_needed_chf": str(needed),
            "pct_of_open_cost": str(100 * needed / open_cost) if open_cost else None,
        }
    return {
        "known_cash_chf": str(known_cash),
        "open_cost_chf": str(open_cost),
        "unresolved": {key: exits[key]["reason"] for key in unresolved},
        "btc_exit_status": (
            exits.get("btc", {}).get("reason", exits.get("btc", {}).get("status"))
            if entries.get("btc", {}).get("status") == "valued"
            else "unentered"
        ),
        "break_even": break_even,
    }


def create(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cohorts(slot INTEGER PRIMARY KEY, intent REAL NOT NULL, plan TEXT NOT NULL,
          ranking BLOB NOT NULL, entry TEXT, due REAL, exit TEXT, result TEXT);
        CREATE TABLE IF NOT EXISTS captures(slot INTEGER, phase TEXT, attempt INTEGER, sample TEXT NOT NULL,
          PRIMARY KEY(slot,phase,attempt));
    """)


def advance(db, snapshot, now=time.time, acquire=collect):
    ts = now()
    row = db.execute("SELECT * FROM cohorts ORDER BY slot DESC LIMIT 1").fetchone()
    if row is None or row["result"]:
        slot = int(ts // HORIZON) * HORIZON
        if row and (row["slot"] >= slot or ts - slot > 420):
            return
        selected = selection(snapshot, clock=now)
        if not selected:
            return
        plan, ranks = selected
        intent = now()
        if row and (int(intent // HORIZON) * HORIZON != slot or intent - slot > 420):
            return
        if any(r["expires_at"] <= intent for r in plan["selection"]):
            return
        with db:
            db.execute(
                "INSERT INTO cohorts(slot,intent,plan,ranking) VALUES(?,?,?,?)",
                (
                    slot,
                    intent,
                    canonical(plan),
                    zlib.compress(canonical(ranks).encode()),
                ),
            )
        return
    slot, plan = row["slot"], json.loads(row["plan"])
    phase = "exit" if row["entry"] else "entry"
    boundary = row["due"] if phase == "exit" else row["intent"]
    if ts < boundary:
        return
    old = [
        json.loads(r[0])
        for r in db.execute(
            "SELECT sample FROM captures WHERE slot=? AND phase=? ORDER BY attempt",
            (slot, phase),
        )
    ]
    entries = json.loads(row["entry"]) if row["entry"] else {}
    current = adjudicate(plan, phase, old, boundary, entries)
    rows = products(plan)
    if phase == "exit":
        members = {
            r["market_key"]
            for i, r in enumerate(plan["selection"], 1)
            if entries.get("rank" + str(i), {}).get("status") == "valued"
        }
        fx = {
            plan["control_and_fx"][r["quote"]]["market_key"]
            for r in plan["selection"]
            if r["market_key"] in members
            and r["quote"] in plan["control_and_fx"]
            and r["quote"] != "CHF"
        }
        if entries.get("btc", {}).get("status") == "valued":
            members.add(plan["control_and_fx"]["BTC"]["market_key"])
        rows = {k: v for k, v in rows.items() if k in members | fx}
    waiting = (
        bool(rows)
        and len(old) < 2
        and any(v["status"] == "missing" for v in current.values())
    )
    if waiting and ts <= boundary + 45:
        at = boundary + (5 if not old else 25)
        if ts < at:
            return
        sample = acquire(rows, phase)
        with db:
            db.execute(
                "INSERT INTO captures VALUES(?,?,?,?)",
                (slot, phase, len(old) + 1, canonical(sample)),
            )
        return
    if phase == "entry":
        # Anchor to the last actual entry observation; never backdate a delayed worker.
        observed = [v["at"] for v in current.values() if v["status"] == "valued"]
        due = max(observed, default=boundary) + HORIZON
        with db:
            db.execute(
                "UPDATE cohorts SET entry=?,due=? WHERE slot=?",
                (canonical(current), due, slot),
            )
    else:
        result = performance(plan, entries, current)
        with db:
            db.execute(
                "UPDATE cohorts SET exit=?,result=? WHERE slot=?",
                (canonical(current), canonical(result), slot),
            )


def report(db):
    records = []
    for row in db.execute("SELECT * FROM cohorts ORDER BY slot DESC"):
        p = json.loads(row["plan"])
        entries = json.loads(row["entry"]) if row["entry"] else None
        exits = json.loads(row["exit"]) if row["exit"] else None
        result = json.loads(row["result"]) if row["result"] else None
        liquidation = None
        if result:
            liquidation = liquidation_coverage(result, entries, exits)
            liquidation["depth_shortfalls"] = {}
            if any(v.get("reason", "").startswith("profundidad:") for v in exits.values()):
                samples = [
                    json.loads(record[0]) for record in db.execute(
                        "SELECT sample FROM captures WHERE slot=? AND phase='exit' ORDER BY attempt",
                        (row["slot"],),
                    )
                ]
                liquidation["depth_shortfalls"] = exit_liquidity(p, entries, samples, row["due"], exits)
        records.append(
            {
                "utc_slot": stamp(row["slot"]),
                "intent_utc": stamp(row["intent"]),
                "exit_due_utc": stamp(row["due"]) if row["due"] else None,
                "snapshot_sha256": p["snapshot_sha256"],
                "ranked_spot_assets": p["ranked_spot_assets"],
                "spot_product_count": p["spot_product_count"],
                "ranking": [
                    {
                        "rank": i,
                        **{
                            k: r[k]
                            for k in (
                                "market_key",
                                "base",
                                "rank_bps",
                                "research_signal",
                                "status",
                            )
                        },
                    }
                    for i, r in enumerate(p["selection"], 1)
                ],
                "entries": entries,
                "exits": exits,
                "result": result,
                "liquidation": liquidation,
            }
        )
    complete = [r["result"] for r in records if r["result"]]
    paired = [
        r for r in complete if r["entries"] and r["rank_minus_btc_chf"] is not None
    ]
    coverage = {
        "cohorts_observed": len(records),
        "cohorts_matured": len(complete),
        "rank_slots": sum(r["slots"] for r in complete),
        "documented_entries": sum(r["entries"] for r in complete),
        "documented_round_trips": sum(r["exits"] for r in complete),
        "unvalued_open_exits": sum(len(r["missing_exits"]) for r in complete),
        "cohorts_with_entry_and_unvalued_exit": sum(bool(r["missing_exits"]) for r in complete),
        "cohorts_with_entry_and_missing_btc": sum(
            r["entries"] > 0 and r["btc_final_chf"] is None for r in complete
        ),
        "paired_with_btc_and_observed_entry": len(paired),
        "rank_outperformed_btc": sum(D(r["rank_minus_btc_chf"]) > 0 for r in paired),
        "mean_rank_minus_btc_chf": str(
            sum(D(r["rank_minus_btc_chf"]) for r in paired) / len(paired)
        )
        if paired
        else None,
    }
    schedule = {
        "timezone": "UTC",
        "selection_window_seconds": 420,
        "holding_seconds": HORIZON,
        "quote_window_seconds": 60,
        "next_nominal_utc_hour": None,
    }
    if records:
        latest = db.execute(
            "SELECT slot,intent,due FROM cohorts ORDER BY slot DESC LIMIT 1"
        ).fetchone()
        next_hour = latest["slot"] + HORIZON
        due = latest["due"] or latest["intent"] + HORIZON
        if due > next_hour + 420:
            next_hour += HORIZON
        schedule["next_nominal_utc_hour"] = stamp(next_hour)
    return {
        "protocol": PROTOCOL,
        "schedule": schedule,
        "coverage": coverage,
        "cohorts": records,
    }


def publish_report(destination, contents):
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(contents, ensure_ascii=True, indent=2), encoding="utf-8")
    temporary.replace(destination)


def publish_direction(db, destination, previous, latest, now):
    from market_replay import rank_direction

    active = latest if latest and rank_direction.START <= latest[0] < rank_direction.END else None
    if now < rank_direction.START:
        marker = ("registered",)
    elif now >= rank_direction.REVIEW:
        marker = ("review", active)
    else:
        hour = int(now // HORIZON) * HORIZON
        marker = ("observing", hour, now > hour + 420, active)
    if marker != previous or not destination.exists():
        publish_report(destination, rank_direction.report(db, now))
    return marker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/rank-forward.sqlite3"))
    parser.add_argument(
        "--snapshot", type=Path, default=Path("data/qunbit-v02/market-universe.json.gz")
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--report", action="store_true")
    mode.add_argument("--stop", action="store_true")
    mode.add_argument("--resume-existing", action="store_true", help="Reanuda un diario activo desde el escritorio")
    args = parser.parse_args()
    directory = args.db.with_name(args.db.name + ".run")
    if args.report:
        with closing(
            sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            print(json.dumps(report(db), ensure_ascii=True, indent=2))
        return
    if args.stop:
        if args.db.is_file() or directory.is_dir():
            directory.mkdir(parents=True, exist_ok=True)
            # The old executable consumes and removes stop. Keep the desktop
            # opt-out separately so it also survives that worker's clean exit.
            (directory / "paused").touch()
            (directory / "stop").touch()
        return
    if args.resume_existing:
        from scripts.performance_watchers import has_cut
        if (not (directory / "enabled").is_file() or not has_cut(args.db, "cohorts", allow_empty=True)
                or any((directory / f).exists() for f in ("paused", "stop"))):
            return
    with exclusive(directory), closing(sqlite3.connect(args.db.resolve().as_uri() +
            ("?mode=rw" if args.resume_existing else "?mode=rwc"), uri=True)) as db:
        db.row_factory = sqlite3.Row
        if args.resume_existing:
            if any((directory / f).exists() for f in ("paused", "stop")):
                return
        else:
            create(db)
            (directory / "enabled").touch()
            (directory / "stop").unlink(missing_ok=True)
            (directory / "paused").unlink(missing_ok=True)
        (directory / "pid").write_text(str(os.getpid()), encoding="ascii")
        try:
            previous = state = last_snapshot = None
            direction_marker, direction_retry = None, 0
            while not (directory / "stop").exists() and not (directory / "paused").exists():
                try:
                    latest = db.execute(
                        "SELECT slot,intent,entry IS NOT NULL,due,result IS NOT NULL FROM cohorts ORDER BY slot DESC LIMIT 1"
                    ).fetchone()
                    state = tuple(latest) if latest else None
                    if previous != state and state:
                        dest = args.db.with_name("rank-forward-latest.json")
                        publish_report(dest, report(db))
                    previous = state
                    if not state or state[-1]:
                        # The engine writes its large public snapshot about every
                        # five minutes. Reopen it once per generation and UTC slot.
                        period = int(time.time() // HORIZON)
                        generation = (period, args.snapshot.stat().st_mtime_ns)
                        if generation != last_snapshot:
                            advance(db, args.snapshot)
                            last_snapshot = generation
                    else:
                        advance(db, args.snapshot)
                except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                    print(type(error).__name__, flush=True)
                if time.monotonic() >= direction_retry:
                    try:
                        direction_marker = publish_direction(
                            db, args.db.with_name("rank-direction-latest.json"),
                            direction_marker, state, time.time(),
                        )
                    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                        print("Informe direccional pendiente:", type(error).__name__, flush=True)
                        direction_retry = time.monotonic() + 60
                time.sleep(
                    2
                    if state
                    and not state[-1]
                    and (state[3] is None or state[3] <= time.time() + 5)
                    else 5
                )
        finally:
            (directory / "pid").unlink(missing_ok=True)
            (directory / "stop").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
