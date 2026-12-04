"""Reconcile native-price, FX and execution components of paper spot inventory spells."""

import argparse
import hashlib
import json
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path

from backend.identity import Denied
from market_replay.holding_episodes import episodes, metadata, seconds
from paper_trading.market_orders import FX, fx_order_terms
from paper_trading.v2_market import SCALE
from paper_trading.v2_sizing import SLIPPAGE
from scripts.morning_paper import provenance, ro
from scripts.portfolio_exit_depth import routes


def fraction(raw):
    return Fraction(str(raw))


def money(raw):
    """Write a finite exact CHF decimal, including subcent terms of the attribution."""
    amount = Fraction(raw)
    with localcontext() as ctx:
        ctx.prec = len(str(abs(amount.numerator))) + len(str(amount.denominator)) + 3
        return format(Decimal(amount.numerator) / Decimal(amount.denominator), "f")


@dataclass(frozen=True)
class Leg:
    mid: Fraction
    touch: Fraction


def leg(book, at, touch):
    if (
        not isinstance(book, dict)
        or book.get("received_at") is None
        or provenance(book, at) is None
    ):
        raise ValueError("libro_ausente_o_fuera_de_hora")
    return Leg(
        (fraction(book["ask"]) + fraction(book["bid"])) / 2, fraction(book[touch])
    )


def split_product(native0, fx0, native1, fx1, quantity):
    return (
        quantity * (native1 - native0) * (fx0 + fx1) / 2,
        quantity * (fx1 - fx0) * (native0 + native1) / 2,
    )


def observations(fill, receipt):
    at, side = fill["hora"], fill["lado"]
    touch = "ask" if side == "buy" else "bid"
    if (
        receipt.get("execution") != "paper"
        or receipt.get("status") != "filled"
        or receipt.get("side") != side
        or abs(seconds(receipt["at"]) - at) > 0.000001
        or fraction(receipt["quantity"]) != Fraction(fill["unidades_minimas"], SCALE)
        or fraction(receipt["gross_chf"]) != Fraction(fill["bruto_centimos"], 100)
        or fraction(receipt["fee_chf"]) != Fraction(fill["comision_centimos"], 100)
        or receipt["book"] != fill["libro_chf"]
    ):
        raise ValueError("recibo_discrepante")
    native_key, fx_key = routes(fill["saldo"], receipt)
    if native_key != receipt["market_key"]:
        raise ValueError("producto_discrepante")
    quote = (
        next((name for name, pair in FX.items() if fx_key == "kraken:" + pair), None)
        if fx_key
        else "CHF"
    )
    if not quote or receipt.get("quote_currency", quote) != quote:
        raise ValueError("divisa_discrepante")
    native_book, fx_book, combined = (
        receipt["native_book"],
        receipt.get("fx_book"),
        receipt["book"],
    )
    native = leg(native_book, at, touch)
    fx = leg(fx_book, at, touch) if fx_key else Leg(Fraction(1), Fraction(1))
    leg(combined, at, touch)
    if any(
        fraction(native_book[k]) * (fraction(fx_book[k]) if fx_key else 1)
        != fraction(combined[k])
        for k in ("ask", "bid")
    ):
        raise ValueError("producto_de_libros_discrepante")
    return (native_key, fx_key), native, fx, quote


def model_costs(fill, receipt, quantity, touch_value, quote):
    """Attribute only when the stored cash, price, leg count and FX settlement reproduce."""
    side = fill["lado"]
    sign = 1 if side == "buy" else -1
    gross = Fraction(fill["bruto_centimos"], 100)
    factor = 1 + sign * Fraction(SLIPPAGE)
    conversion = receipt.get("fx_order")
    counts = [receipt["execution_legs"]] if "execution_legs" in receipt else [1, 2]
    for legs in counts:
        if legs not in (1, 2) or (legs == 2 and not receipt.get("fx_book")):
            continue
        modeled = touch_value * factor**legs
        settled = modeled
        if conversion is not None:
            if legs != 2:
                continue
            try:
                if (
                    not 0
                    < float(conversion["rules"]["catalog_observed_at"])
                    <= fill["hora"]
                ):
                    continue
                recovered = fx_order_terms(
                    {
                        "native_depth": receipt["native_book"],
                        "fx_depth": receipt["fx_book"],
                        "quote": quote,
                        "fx_rules": conversion["rules"],
                    },
                    side,
                    fill["unidades_minimas"],
                )
                if recovered != conversion:
                    continue
                settled = fraction(recovered["settlement_chf"])
            except ArithmeticError, Denied, KeyError, TypeError, ValueError:
                continue
        # Floating price is descriptive; legacy paper cash was rounded up on buys and down on sells.
        cents = settled * 100
        billed = (
            -(-cents.numerator // cents.denominator)
            if sign == 1
            else cents.numerator // cents.denominator
        )
        if billed == fill["bruto_centimos"] and float(
            settled / quantity
        ) == receipt.get("price_chf"):
            return {
                "deslizamiento_modelado": sign * (modeled - touch_value),
                "lote_conversion": sign * (settled - modeled),
                "redondeo_caja": sign * (gross - settled),
            }
    return {"punta_a_caja_sin_desglose": sign * (gross - touch_value)}


MOVES = (
    "movimiento_nativo",
    "movimiento_divisa",
    "valoracion_pendiente_desde_ultima_orden",
)
COSTS = (
    "horquilla_nativa",
    "horquilla_divisa",
    "deslizamiento_modelado",
    "lote_conversion",
    "redondeo_caja",
    "punta_a_caja_sin_desglose",
    "comision",
)
BOUNDS = ("margen_por_interaccion_movimiento", "margen_por_interaccion_horquilla")


def breakdown(episode, fills, raws):
    holdings = Fraction(0)
    previous = None
    terms = Counter()
    unsplit = 0
    for ref in episode["referencias"]:
        if not ref.startswith("ampliados/"):
            raise ValueError("episodio_con_nucleo_o_aportacion")
        fill, receipt = fills[ref], raws[ref]
        key, native, fx, quote = observations(fill, receipt)
        if previous is not None:
            old_key, old_native, old_fx = previous
            if key != old_key:
                raise ValueError("ruta_modificada")
            native_move, fx_move = split_product(
                old_native.mid, old_fx.mid, native.mid, fx.mid, holdings
            )
            terms["movimiento_nativo"] += native_move
            terms["movimiento_divisa"] += fx_move
            terms[BOUNDS[0]] += (
                abs(holdings * (native.mid - old_native.mid) * (fx.mid - old_fx.mid))
                / 2
            )
        quantity = Fraction(fill["unidades_minimas"], SCALE)
        signed = quantity if fill["lado"] == "buy" else -quantity
        native_spread, fx_spread = split_product(
            native.mid, fx.mid, native.touch, fx.touch, signed
        )
        terms["horquilla_nativa"] += native_spread
        terms["horquilla_divisa"] += fx_spread
        terms[BOUNDS[1]] += (
            quantity * abs((native.touch - native.mid) * (fx.touch - fx.mid)) / 2
        )
        costs = model_costs(
            fill, receipt, quantity, quantity * native.touch * fx.touch, quote
        )
        unsplit += "punta_a_caja_sin_desglose" in costs
        terms.update(costs)
        terms["comision"] += Fraction(fill["comision_centimos"], 100)
        previous = key, native, fx
        holdings += signed
    if holdings != Fraction(episode["unidades_abiertas"], SCALE):
        raise RuntimeError("Diferencia de unidades con el episodio")
    if episode["marca_centimos"] is None:
        raise ValueError("valoracion_final_ausente")
    if holdings:
        terms["valoracion_pendiente_desde_ultima_orden"] = (
            Fraction(episode["marca_centimos"], 100)
            - holdings * previous[1].mid * previous[2].mid
        )
    net = sum(terms[k] for k in MOVES) - sum(terms[k] for k in COSTS)
    if net != Fraction(episode["resultado_neto_centimos"], 100):
        raise RuntimeError("El desglose no reproduce el neto al céntimo")
    terms["neto"] = net
    return terms, unsplit


def analyze(snapshot, db):
    db.execute("BEGIN")
    evidence = metadata(db, snapshot)
    reference = episodes(snapshot, evidence)
    fills = {
        f"{r['origen']}/{r['secuencia']}": r for r in snapshot["recibos_normalizados"]
    }
    limit = max((i for source, i in evidence if source == "ampliados"), default=0)
    raws = {
        f"ampliados/{r[0]}": json.loads(r[1])
        for r in db.execute(
            "SELECT rowid,receipt FROM market_fills WHERE rowid<=?", (limit,)
        )
    }
    groups = {state: Counter() for state in ("abierto", "cerrado")}
    excluded = Counter()
    excluded_net = 0
    account_complete = True
    details = []
    for ep in reference["episodios"]:
        row = {
            k: ep[k]
            for k in (
                "saldo",
                "numero",
                "estado",
                "referencias",
                "resultado_neto_centimos",
                "marca_vigente",
            )
        }
        try:
            terms, unsplit = breakdown(ep, fills, raws)
        except (ValueError, KeyError, TypeError, ArithmeticError) as err:
            row["exclusion"] = str(err)
            excluded[row["exclusion"]] += 1
            if ep["resultado_neto_centimos"] is None:
                account_complete = False
            else:
                excluded_net += ep["resultado_neto_centimos"]
        else:
            grp = groups[ep["estado"]]
            grp["episodios"] += 1
            grp["recibos"] += len(ep["referencias"])
            grp["recibos_sin_modelo"] += unsplit
            grp["movimiento_nativo_negativo"] += terms["movimiento_nativo"] < 0
            grp.update(terms)
            row["chf"] = {k: money(terms[k]) for k in (*MOVES, *COSTS, "neto")}
            row["sensibilidad_chf"] = {k: money(terms[k]) for k in BOUNDS}
        details.append(row)
    known = sum(g["neto"] for g in groups.values()) + Fraction(excluded_net, 100)
    if account_complete and known != Fraction(
        reference["total"]["resultado_neto_centimos"], 100
    ):
        raise RuntimeError("Las coberturas no concilian con el total")
    return {
        "corte": snapshot["corte_utc"],
        "recibos": len(fills),
        "episodios": len(details),
        "total_neto_centimos": reference["total"]["resultado_neto_centimos"],
        "exclusiones": dict(excluded),
        "neto_conocido_excluido_centimos": excluded_net,
        "con_desglose": {
            state: {
                **{
                    k: g[k]
                    for k in (
                        "episodios",
                        "recibos",
                        "recibos_sin_modelo",
                        "movimiento_nativo_negativo",
                    )
                },
                "chf": {k: money(g[k]) for k in (*MOVES, *COSTS, "neto")},
                "sensibilidad_chf": {k: money(g[k]) for k in BOUNDS},
            }
            for state, g in groups.items()
        },
        "detalle": details,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--private-output", type=Path)
    args = parser.parse_args()
    raw = args.snapshot.read_bytes()
    with closing(ro(args.db)) as db:
        report = analyze(json.loads(raw), db)
    report["snapshot_sha256"] = hashlib.sha256(raw).hexdigest()
    if args.private_output:
        with args.private_output.open("x", encoding="utf-8") as file:
            json.dump(report, file, ensure_ascii=False, indent=2, allow_nan=False)
    print(
        json.dumps(
            {k: v for k, v in report.items() if k != "detalle"},
            indent=2,
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    main()
