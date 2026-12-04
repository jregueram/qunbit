"""Dated CHF liquidation marks on incremental open paper episodes. Read-only and offline."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
import hashlib
import json
import math
from pathlib import Path
import time

from backend.verdicts import readonly
from market_replay import qpu_contribution as execution
from market_replay import weekly_tactical_replay as cohort
from paper_trading.market_orders import FX, converted
from paper_trading.qpu_forward import depth
from paper_trading.v2_market import PAIRS, SCALE, stamp
from paper_trading.v2_sizing import paper_fee
from scripts import frozen_portfolio, portfolio_exit_depth

PROTOCOL = cohort.ROOT / "docs/PROTOCOLO_MARCAS_TACTICAS.md"


def routes_for(episodes, marks, now):
    pairs, books, conflicts, excluded = {}, {}, set(), {}
    for asset, event in episodes.items():
        if asset not in marks:
            excluded[asset] = "sin_libro_reciente"
            continue
        try:
            mark = marks[asset]
            expected = event["route"]
            if expected.startswith("core/"):
                expected = "kraken:" + PAIRS[asset]
            native, fx = portfolio_exit_depth.routes("@" + expected, mark)
            for key, raw in [(native, mark["native_book"]), (fx, mark.get("fx_book"))]:
                if key is None:
                    continue
                book = depth(raw)
                if (not book.current(now) or book.received_at is None
                    or min(book.received_at, book.bid_at) <= event["last_fill"]):
                    raise ValueError("libro_no_posterior_o_caducado")
                prior = books.get(key)
                version = (book.bid_at, book.received_at)
                if prior is None or version > (prior.bid_at, prior.received_at):
                    books[key] = book
                elif version == (prior.bid_at, prior.received_at) and (
                    book.bid, book.bid_size) != (prior.bid, prior.bid_size):
                    conflicts.add(key)
            pairs[asset] = native, fx
        except (ValueError, KeyError, TypeError, ArithmeticError):
            excluded[asset] = "libro_sin_ruta_o_sin_fecha_posterior"
    return pairs, books, conflicts, excluded


def individual_mark(event, native, fx, books, rules, now, remaining):
    nb = books[native]
    fb = books[fx] if fx else None
    lot = rules.get(native, {})
    quote = lot.get("quote")
    fx_lot = rules.get(fx, {}) if fx else {}
    if (not quote or (fx is None and quote != "CHF") or
        (fx and (fx != "kraken:" + FX.get(quote, "") or fx_lot.get("base") != quote
                 or fx_lot.get("quote") != "CHF"))):
        raise ValueError("catalogo_sin_ruta_vigente")
    for book in [nb, fb] if fb else [nb]:
        if min(book.bid_at, book.received_at) <= event["last_fill"] or not book.current(now):
            raise ValueError("libro_comun_no_vigente")
    venue, symbol = native.split(":", 1)
    label = venue + " · " + symbol + (" × Kraken " + fx.split(":", 1)[1] if fx else "")
    data = dict(market_key=native, source=label, quote=quote, native_book=nb.record(),
                fx_book=fb.record() if fb else None, captured_at=now,
                lot_rules={**lot, "fx_rules": fx_lot})
    cap = remaining(native, data, now)
    count = 2 if fb else 1
    rates = event["entry_rates"]
    covered = (event["known_rates"] and isinstance(rates, list) and len(rates) == count
               and all(type(r) in (int, float) and math.isfinite(r) and 0 <= r < 10000 for r in rates))
    rounded = execution.venue_flow((converted(nb, fb), None, count, data, cap), "sell",
                                   D(event["units"]) / SCALE, rates if covered else [0] * count)
    proceeds, fee, use = rounded
    gross = proceeds + fee
    booked = event["proceeds"] - event["paid"]
    result = dict(units=event["units"], last_fill=event["last_fill"], paid_cents=event["paid"],
                  realized_sales_gross_cents=event["proceeds"], actual_fees_cents=event["fees"],
                  reserved_paid_fees_cents=event["reserve"] if covered else None,
                  remaining_gross_cents=gross, remaining_paper_fee_cents=paper_fee(gross, count),
                  remaining_reserved_fee_cents=fee if covered else None,
                  paper_pnl_cents=booked - event["fees"] + gross - paper_fee(gross, count),
                  reserve_pnl_cents=booked - event["reserve"] + proceeds if covered else None,
                  entry_schedule_bps=rates if covered else None, quote=data,
                  depth_by_leg={key: dict(required=str(units), remaining=str(cap[key]))
                                for key, (_price, units) in use.items()})
    return result, use, cap


def value(episodes, marks, rules, now, remaining):
    pairs, books, conflicts, excluded = routes_for(episodes, marks, now)
    details, demand, capacity = {}, Counter(), {}
    for asset, (native, fx) in pairs.items():
        if native in conflicts or fx in conflicts:
            excluded[asset] = "libros_incompatibles"
            continue
        try:
            row, use, cap = individual_mark(episodes[asset], native, fx, books, rules, now, remaining)
        except (ValueError, KeyError, TypeError, ArithmeticError) as err:
            excluded[asset] = str(err) if isinstance(err, ValueError) and str(err).isidentifier() else "expediente_incompleto"
            continue
        details[asset] = row
        for key, (_price, units) in use.items():
            demand[key] += units
            capacity[key] = min(capacity.get(key, cap[key]), cap[key])
    insufficient = sum(q > capacity[key] for key, q in demand.items())
    complete = bool(episodes) and len(details) == len(episodes) and not insufficient
    with_reserve = sum(r["reserve_pnl_cents"] is not None for r in details.values())
    summary = dict(open_comparable=len(episodes), individually_priced=len(details),
                   individually_priced_with_fee_schedule=with_reserve, shared_shortfalls=insufficient,
                   exclusions=dict(Counter(excluded.values())),
                   status=("sin_episodios_abiertos" if not episodes else "cobertura_completa" if complete
                           else "cobertura_parcial" if details else "sin_valoracion"),
                   incremental_paper_pnl_chf=sum(r["paper_pnl_cents"] for r in details.values()) / 100 if complete else None,
                   incremental_reserved_pnl_chf=sum(r["reserve_pnl_cents"] for r in details.values()) / 100
                   if complete and with_reserve == len(episodes) else None,
                   keep_chf_pnl=0 if episodes else None)
    return dict(summary=summary, private_marks=details, private_unpriced=excluded)


def observe(path, asof):
    with closing(readonly(path)) as db:
        closed, episodes = cohort.attribution(cohort.read_events(db, asof), asof)
        marks, needed = {}, set()
        cycle = None
        for asset, event in episodes.items():
            route = event["route"]
            core = asset in PAIRS and route in ("core/" + asset, "kraken:" + PAIRS[asset])
            deposit = asset if core else "@" + route
            try:
                if core and cycle is None:
                    cycle = frozen_portfolio.cycle_at(db, asof)
                mark, _ = frozen_portfolio.market_data(db, deposit, cycle, asof)
                if mark:
                    needed.update(k for k in portfolio_exit_depth.routes(deposit, mark) if k)
                    marks[asset] = mark
            except (ValueError, KeyError, TypeError, ArithmeticError):
                continue
        rules = portfolio_exit_depth.catalog_rules(path.parent, asof, needed)
        analysis = value(episodes, marks, rules, asof,
                         lambda key, data, at: execution.remaining_depth(db, key, data, at, "sell"))
    return dict(asof=stamp(asof), protocol_sha256=hashlib.sha256(PROTOCOL.read_text("utf-8").encode()).hexdigest(),
                closed_comparable=closed["closed_paired"], mixed_excluded=closed["mixed_excluded"], **analysis)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, required=True)
    cli.add_argument("--asof", help="Corte ISO con huso horario")
    cli.add_argument("--private-output", type=Path, help="Archivo nuevo que conserva libros y lotes")
    args = cli.parse_args()
    now = time.time()
    stamp_in = datetime.fromisoformat(args.asof) if args.asof else None
    if stamp_in and not stamp_in.tzinfo:
        cli.error("El corte requiere huso horario")
    cutoff = stamp_in.timestamp() if stamp_in else now
    if not cohort.START_FORWARD <= cutoff <= now:
        cli.error("El corte debe pertenecer al periodo observado")
    result = observe(args.db.resolve(), cutoff)
    if args.private_output:
        with args.private_output.open("x", encoding="utf-8") as file:
            json.dump(result, file, indent=2, allow_nan=False)
            file.write("\n")
    print(json.dumps({k: v for k, v in result.items() if not k.startswith("private_")}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
