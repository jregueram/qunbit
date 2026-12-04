"""Observed best-bid exit capacity for independent paper portfolios. No orders or network."""

import gzip
import json
import sqlite3
from collections import Counter
from decimal import Decimal as D
from pathlib import Path

from backend.identity import Denied
from backend.market_sources import URLS
from paper_trading.market_orders import FX, check_market_lot, converted, remaining_levels
from paper_trading.qpu_forward import depth
from paper_trading.v2_market import PAIRS, SCALE
from paper_trading.v2_sizing import MIN_GROSS_CENTS, SLIPPAGE, amount

MAX_CATALOG_AGE = (
    21600  # Producer refreshes each venue's public trading metadata every six hours.
)


def routes(deposit, mark):
    native = (
        "kraken:" + PAIRS[deposit]
        if deposit in PAIRS
        else deposit.removeprefix("@")
        if deposit.startswith("@")
        else ""
    )
    source = mark.get("source") or ""
    head, sep, cross = source.rpartition(" × Kraken ")
    venue, _, symbol = (head if sep else source).partition(" · ")
    if (
        not native
        or native != venue.lower() + ":" + symbol
        or (sep and cross not in FX.values())
        or bool(mark.get("fx_book")) != bool(sep)
    ):
        raise ValueError("Ruta de conversión no identificada")
    return native, "kraken:" + cross if sep else None


def catalog_rules(directory, now, keys):
    path = Path(directory) / "market-universe.json.gz"
    try:
        with path.open("rb") as file:
            import os

            if os.fstat(file.fileno()).st_mtime > now:
                return {}
            with gzip.GzipFile(fileobj=file) as stream:
                raw = stream.read(32_000_001)
        if len(raw) > 32_000_000:
            return {}
        data = json.loads(raw)
        if data.get("schema") != 1:
            return {}
        result = {}
        for key in keys:
            venue, symbol = key.split(":", 1)
            row = data["venues"].get(venue, {}).get(key)
            if (
                not row
                or venue not in URLS
                or row.get("market_id") != symbol
                or row.get("market_key") != key
            ):
                continue
            at = row.get("catalog_observed_at")
            if at is None or not 0 <= now - at <= MAX_CATALOG_AGE:
                continue
            result[key] = {
                k: row.get(k)
                for k in (
                    "quantity_step",
                    "min_quantity",
                    "min_quote",
                    "base",
                    "quote",
                    "catalog_observed_at",
                )
            }
            result[key]["source"] = URLS[venue][0]
        return result
    except OSError, ValueError, TypeError, KeyError, EOFError:
        return {}


def ledger_bid_capacity(db, key, book):
    """Query the same native bid (including an FX bid) as the paper executor."""
    if db is None:
        return None, "Sin lectura del diario de liquidez"
    row = {"market_key": key, "native_depth": book.record()}
    try:
        # A zero-quantity probe returns the prior spend without reserving any size.
        used = remaining_levels(db, row, "sell", 0, persist_observations=False)
    except Denied as exc:
        return D(0), exc.reason
    except sqlite3.Error:
        return None, "Diario de liquidez no verificable"
    return book.bid_size - D(used[0][3]), None


def portfolio(holdings, marks, rules, now, *, capacity=None):
    deposits = {k: q for k, q in sorted(holdings.items()) if k != "CHF" and q}
    pairs = {}
    books = {}
    problems = {}
    quantity = Counter()
    paper_quantity = Counter()
    info = {}

    def problem(key, reason):
        flags = problems.setdefault(key, [])
        if reason not in flags:
            flags.append(reason)

    for key in deposits:
        try:
            mark = marks[key]
            native, fx = routes(key, mark)
            pairs[key] = (native, fx)
            for leg, field in ((native, "native_book"), (fx, "fx_book")):
                if not leg:
                    continue
                raw = mark.get(field)
                if not raw:
                    raise ValueError("Falta cantidad al bid")
                book = depth(raw)
                if not book or book.received_at is None or not book.current(now):
                    raise ValueError("Libro caducado o sin recepción")
                # All routes share a single dated bid for the *same* venue and instrument.
                prev = books.get(leg)
                if not prev or (book.bid_at, book.received_at) > (
                    prev.bid_at,
                    prev.received_at,
                ):
                    books[leg] = book
                elif (
                    book.bid_at == prev.bid_at
                    and book.received_at == prev.received_at
                    and (book.bid, book.bid_size) != (prev.bid, prev.bid_size)
                ):
                    problem(leg, "Dos libros incompatibles con la misma marca temporal")
        except ValueError, TypeError, KeyError, ArithmeticError:
            problem(key, "Falta una punta fechada con cantidad e identidad de plaza")
    marked = net = 0
    for key, units in deposits.items():
        if key in problems or key not in pairs:
            continue
        native, fx = pairs[key]
        nb = books.get(native)
        fb = books.get(fx)
        if not nb or (fx and not fb):
            continue
        q = D(units) / SCALE
        quantity[native] += q
        paper_quantity[native] += q
        demand = q * nb.bid * (1 - SLIPPAGE)
        if fx:
            quantity[fx] += q * nb.bid
            paper_quantity[fx] += demand
        marked += 1
        native_rules = rules.get(native, {})
        fx_rules = rules.get(fx, {}) if fx else None
        required = ("quantity_step", "min_quantity", "min_quote")
        try:
            for venue_rules in [native_rules] + ([fx_rules] if fx else []):
                if (
                    not all(D(str(venue_rules.get(k) or 0)) > 0 for k in required)
                    or not 0
                    <= now - venue_rules["catalog_observed_at"]
                    <= MAX_CATALOG_AGE
                ):
                    raise ValueError("Mínimos o paso sin evidencia vigente")
            quote = native_rules.get("quote")
            if (
                fx
                and (
                    "kraken:" + FX.get(quote, "") != fx
                    or fx_rules.get("base") != quote
                    or fx_rules.get("quote") != "CHF"
                )
            ) or (not fx and quote != "CHF"):
                raise ValueError("La divisa de liquidación no corresponde al catálogo")
            row = {
                **native_rules,
                "native_depth": nb.record(),
                "fx_depth": fb.record() if fx else None,
                "fx_rules": fx_rules,
            }
            con = check_market_lot(row, "sell", units)
            settled = None
            if con:
                converted_quantity = D(con["quantity"])
                paper_quantity[fx] += converted_quantity - demand
                if converted_quantity != demand:
                    problem(
                        key, "Hay un resto de la divisa intermedia inferior al paso FX"
                    )
                settled = D(con["settlement_chf"])
            _, gross, fee = amount(
                converted(nb, fb),
                "sell",
                units,
                legs=2 if fx else 1,
                settled_chf=settled,
            )
            if gross < MIN_GROSS_CENTS or gross <= fee:
                raise ValueError("Nocional inferior al mínimo del modelo paper")
            net += gross - fee
        except Denied as exc:
            problem(key, exc.reason)
        except (TypeError, ValueError, KeyError, ArithmeticError) as err:
            problem(
                key,
                str(err)
                if isinstance(err, ValueError)
                else "Reglas no verificables para el depósito",
            )
    insufficient = 0
    unavailable = 0
    for leg, q in sorted(quantity.items()):
        book = books[leg]
        sufficient = q <= book.bid_size
        if not sufficient:
            insufficient += 1
        if paper_quantity[leg] > book.bid_size:
            problem(leg, "El volumen conjunto supera la punta compradora")
        info[leg] = {
            "cantidad_requerida": str(q),
            "cantidad_visible": str(book.bid_size),
            "bid": str(book.bid),
            "en_punta": sufficient,
            "hora_mercado": book.bid_at,
            "hora_recepcion": book.received_at,
        }
        if capacity is not None:
            admissible, reason = capacity(leg, book)
            info[leg].update(
                cantidad_requerida_paper=str(paper_quantity[leg]),
                cantidad_admisible_paper=str(admissible) if admissible is not None else None,
            )
            if admissible is None or paper_quantity[leg] > admissible:
                unavailable += 1
                problem(leg, reason or "La cantidad conjunta supera el volumen restante del diario paper")
    good = not problems and marked == len(deposits)
    return {
        "depositos": len(deposits),
        "depositos_con_libros": marked,
        "patas_con_demanda": len(quantity),
        "patas_insuficientes": insufficient,
        "patas_no_cubiertas_tras_diario": unavailable if capacity is not None else None,
        "cobertura_conjunta_en_punta": marked == len(deposits)
        and insufficient == 0
        and not any("Dos libros" in s for flags in problems.values() for s in flags),
        "completa_con_costes_y_lotes": good,
        "neto_paper_chf_centimos": holdings.get("CHF", 0) + net if good else None,
        "limitaciones": problems,
        "patas": info,
    }


def comparison(live, frozen, added, initial, marks, now, directory, *, wallet=None):
    keys = set()
    for deposit, mark in marks.items():
        try:
            keys.update(k for k in routes(deposit, mark) if k)
        except TypeError, ValueError:
            continue
    rules = catalog_rules(directory, now, keys)
    fixed = {**frozen, "CHF": frozen.get("CHF", 0) + added}
    return {
        "modelo": "Venta al mejor bid con 0,05 % de deslizamiento y comisión paper por pata. La cartera operada descuenta los consumos de su diario. Conservar inventario modela una cartera independiente con la profundidad pública íntegra. Las rutas que requieren FX presuponen financiación en esa plaza. La liquidez puede retirarse.",
        "reglas": rules,
        "operada": portfolio(live, marks, rules, now, capacity=lambda key, book: ledger_bid_capacity(wallet, key, book)),
        "conservada": portfolio(fixed, marks, rules, now),
        "efectivo": {"neto_paper_chf_centimos": initial + added},
    }


def markdown(data):
    lines = [
        "",
        "## Capacidad de venta al mejor bid",
        "",
        "Cada escenario utiliza por separado la cantidad visible en cada plaza y comparte el volumen FX entre sus depósitos. El P/L anterior usa precios medios.",
        "",
        "| Escenario | Depósitos con libros | Puntas públicas insuficientes | Puntas sin capacidad acreditada tras consumos | Neto modelado en CHF |",
        "|---|---:|---:|---:|---:|",
    ]
    for key, title in (
        ("operada", "Cartera operada"),
        ("conservada", "Conservar inventario"),
    ):
        side = data[key]
        n = side["neto_paper_chf_centimos"]
        missing = side["patas_no_cubiertas_tras_diario"] if key == "operada" else "Cartera independiente"
        lines.append(
            f"| {title} | {side['depositos_con_libros']}/{side['depositos']} | {side['patas_insuficientes']} | {missing} | "
            + ("Sin cobertura integral" if n is None else f"{n / 100:.2f}")
            + " |"
        )
    lines.append(
        f"| Conservar CHF | Efectivo | 0 | 0 | {data['efectivo']['neto_paper_chf_centimos'] / 100:.2f} |"
    )
    lines += [
        "",
        "La cobertura de profundidad se informa antes de costes, mínimos y ejecución. El neto exige lotes, reglas fechadas, ausencia de sobrantes y capacidad para todo el inventario en las puntas. Los volúmenes o cantidades sin valorar quedan pendientes.",
    ]
    return lines
