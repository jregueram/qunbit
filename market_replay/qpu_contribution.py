"""Reproduce una comparación pareada de decisiones físicas archivadas sin contactar proveedores."""

import argparse
import hashlib
import json
import math
import time
from collections import Counter
from contextlib import ExitStack, closing
from datetime import date, datetime
from decimal import Decimal as D
from pathlib import Path
from statistics import median

from backend.verdicts import epoch, quantity, readonly
from backend.identity import Denied
from engines.quantum.physical import Physical
from market_replay.qpu_review import END, RegisteredReview
from paper_trading.market_orders import FX, check_market_lot, converted
from paper_trading.v2_market import PAIRS, SCALE, Book, stamp
from paper_trading.v2_sizing import FEE, MIN_FEE_CENTS, MIN_GROSS_CENTS, SLIPPAGE, amount, reserved_fee_cents

BAR = 300
EXIT_GRACE = 60


def approvals(db, cutoff):
    seen = {}
    jobs = 0
    records = db.execute(
        """SELECT * FROM jobs WHERE completed IS NOT NULL AND completed<=? AND
        job_id IS NOT NULL AND status IN ('completed','expired') ORDER BY completed""",
        (cutoff,),
    )
    for r in records:
        src = dict(r)
        if not src["backend"] or not src["counts"]:
            continue
        src.setdefault("provider_finished", None)
        src.setdefault("used_seconds", None)
        src["status"] = "completed"
        try:
            evidence = Physical._view(src)
        except (
            ValueError,
            TypeError,
            KeyError,
            StopIteration,
            IndexError,
            OverflowError,
        ):
            continue
        if not evidence["physical"]:
            continue
        jobs += 1
        for key, proof in evidence["valid_assets"].items():
            native = key in PAIRS
            if not (native or ":" in key) or not proof["accepted"]:
                continue
            market = "kraken:" + PAIRS[key] if native else key
            seen[(src["job_id"], market)] = {
                **proof,
                "known": src["completed"],
                "core": native,
                "backend": src["backend"],
            }
    return jobs, seen


def read_book(raw):
    return Book(
        *[D(str(raw[k])) for k in ("bid", "ask", "bid_size", "ask_size")],
        *[epoch(raw[k]) for k in ("bid_at", "ask_at", "received_at")],
    )


def instruments(key, data):
    native = read_book(data["native_book"])
    legs = {key: native}
    fx = None
    if data["fx_book"]:
        suffix = data["source"].rsplit(" × Kraken ", 1)
        if len(suffix) != 2 or suffix[1] not in FX.values():
            raise ValueError("Cruce sin procedencia")
        fx = read_book(data["fx_book"])
        legs["kraken:" + suffix[1]] = fx
    return native, fx, legs


def remaining_depth(db, key, data, at, side):
    native, _fx, legs = instruments(key, data)
    touch = "ask" if side == "buy" else "bid"
    native_impact = 1 + SLIPPAGE if side == "buy" else 1 - SLIPPAGE
    cap = {
        instrument: getattr(book, touch + "_size") for instrument, book in legs.items()
    }
    # Conservative: with sparse history, a return to the same price does not
    # prove that its depth replenished. Reserve all archived fills at that level.
    for row in db.execute(
        "SELECT market_key,receipt FROM market_fills WHERE side=? AND at<=?", (side, at)
    ):
        trade = json.loads(row["receipt"])
        historic_native, _, spent_legs = instruments(row["market_key"], trade)
        units = quantity(trade["quantity"])
        if units is None:
            raise ValueError("Cantidad archivada inválida")
        for instrument in legs.keys() & spent_legs.keys():
            if getattr(legs[instrument], touch) == getattr(
                spent_legs[instrument], touch
            ):
                if instrument == row["market_key"]:
                    consumed = units
                elif trade.get("fx_order"):
                    fx_order = trade["fx_order"]
                    consumed = quantity(fx_order["quantity"])
                    if fx_order["market_key"] != instrument or consumed is None or consumed <= 0:
                        raise ValueError("Conversión histórica no verificable")
                else:
                    consumed = units * getattr(historic_native, touch)
                    if trade.get("execution_legs") == 2:
                        consumed *= native_impact
                cap[instrument] -= consumed
    # Core trades handled by the separate native engine may have shared an FX
    # leg. Do not silently assume that their level was available.
    for asset, symbol in PAIRS.items():
        instrument = "kraken:" + symbol
        if instrument not in legs:
            continue
        for row in db.execute(
            """SELECT f.units,c.books FROM fills f JOIN cycles c ON f.cycle=c.id
                              WHERE f.side=? AND f.asset=? AND f.at<=?""",
            (side, asset, at),
        ):
            other = json.loads(row["books"])[asset]
            if D(str(other[touch])) == getattr(legs[instrument], touch):
                cap[instrument] -= D(row["units"]) / SCALE
    return cap


def available_units(key, native, cap, side, execution_legs):
    touch = "ask" if side == "buy" else "bid"
    impact = 1 + SLIPPAGE if side == "buy" else 1 - SLIPPAGE
    fx_per_unit = getattr(native, touch) * (impact if execution_legs == 2 else 1)
    return max(D(0), min(n if k == key else n / fx_per_unit for k, n in cap.items()))


def first_snapshot(db, key, start, end, side):
    # The valuation journal also has two-sided native+FX market data even for a
    # mark without an execution. A midprice by itself is never eligible.
    records = []
    for row in db.execute(
        "SELECT at,receipt FROM market_fills WHERE market_key=? AND at BETWEEN ? AND ?",
        (key, start, end),
    ):
        try:
            records.append((row["at"], json.loads(row["receipt"])))
        except ValueError, TypeError:
            continue
    for row in db.execute(
        """SELECT recorded_at,source,native_book,fx_book FROM market_mark_history
                         WHERE wallet_asset=? AND recorded_at BETWEEN ? AND ?""",
        ("@" + key, start, end),
    ):
        try:
            records.append(
                (
                    row["recorded_at"],
                    {
                        "source": row["source"],
                        "native_book": json.loads(row["native_book"]),
                        "fx_book": json.loads(row["fx_book"])
                        if row["fx_book"]
                        else None,
                    },
                )
            )
        except ValueError, TypeError:
            continue
    for at, data in sorted(records, key=lambda item: item[0]):
        try:
            native, fx, legs = instruments(key, data)
            if not all(b.current(at) and b.received_at >= start for b in legs.values()):
                continue
            book = converted(native, fx)
        except ValueError, TypeError, KeyError, ArithmeticError:
            continue
        try:
            cap = remaining_depth(db, key, data, at, side)
            capacity = available_units(key, native, cap, side, 1)
        except ValueError, TypeError, KeyError, ArithmeticError:
            capacity = None
        return at, book, capacity
    return None


def cents_result(units, entry, exit, legs=1):
    if not units:
        return 0, 0
    scaled = units * SCALE
    if scaled != scaled.to_integral():
        raise ValueError("Unidades fuera de la precisión del diario")
    _, paid, fee_buy = amount(entry, "buy", int(scaled), legs=legs)
    _, received, fee_sell = amount(exit, "sell", int(scaled), legs=legs)
    return received - paid - fee_buy - fee_sell, fee_buy + fee_sell


def compare_event(wallet, decision, cutoff):
    when = decision["at"]
    next_close = (math.floor(when / BAR) + 1) * BAR
    if cutoff < next_close + EXIT_GRACE:
        return None, "ventana_salida_sin_madurar"
    key = decision["key"]
    entry = first_snapshot(
        wallet,
        key,
        math.nextafter(when, math.inf),
        math.nextafter(next_close, -math.inf),
        "buy",
    )
    exits = first_snapshot(wallet, key, next_close, next_close + EXIT_GRACE, "sell")
    if not entry or not exits:
        return None, (
            "faltan_ambos_libros_chf"
            if not entry and not exits
            else "falta_entrada_chf"
            if not entry
            else "falta_salida_chf"
        )
    # Select by time alone. Do not shop subsequent books for a better price
    # or for more depth after looking at the first public BBO.
    ent_time, buy, entry_size = entry
    exit_time, sell, exit_size = exits
    before, after = decision["before"], decision["after"]
    if entry_size is None or exit_size is None:
        return None, "consumo_de_liquidez_anterior_no_verificable"
    if max(before, after) > min(entry_size, exit_size):
        return None, "profundidad_insuficiente_para_ambos"
    x, fees_x = cents_result(before, buy, sell)
    y, fees_y = cents_result(after, buy, sell)
    _, principal, entry_fee = amount(buy, "buy", int(before * SCALE))
    return {
        "committee": x,
        "hardware": y,
        "cash": 0,
        "diff": y - x,
        "fees_committee": fees_x,
        "fees_hardware": fees_y,
        "initial_cents": principal + entry_fee,
        "entry_delay_s": ent_time - when,
        "exit_delay_s": exit_time - next_close,
    }, None


def forward_book(row, column, start, end, side, wallet, key):
    observed = row[column + "_at"]
    if observed is None or not start <= observed <= end:
        raise ValueError("libro_" + column + "_ausente")
    data = json.loads(row[column + "_book"])
    native, fx, books = instruments(key, data)
    all_current = all(
        b.current(observed) and b.received_at >= start for b in books.values()
    )
    if (
        not all_current
        or data.get("market_key") != key
        or data["captured_at"] != observed
        or read_book(data["book"]) != converted(native, fx)
    ):
        raise ValueError("libro_" + column + "_sin_trazabilidad")
    cap = remaining_depth(wallet, key, data, observed, side)
    legs = 2 if fx else 1
    return converted(native, fx), available_units(key, native, cap, side, legs), legs, data, cap


def sale(units, book, legs):
    if not units:
        return 0, 0
    _, gross, fee = amount(book, "sell", int(units * SCALE), legs=legs)
    return gross - fee, fee


def sale_comparison(quantity, inventory, entry, exit, capital, legs):
    now, fee0 = sale(quantity, entry, legs)
    later, fee1 = sale(inventory - quantity, exit, legs)
    return now + later - capital, fee0 + fee1


def venue_rates(facts, when, legs):
    if facts.get("baseline_sizing_version") != 2:
        raise ValueError("version_sin_dimensionamiento_independiente")
    schedule = facts["costs"].get("venue_schedule")
    if not isinstance(schedule, dict):
        raise ValueError("sin_tarifa_archivada")
    rates, basis = schedule["per_side_bps"], schedule["basis"]
    if (len(rates) != legs or len(basis) != legs
        or schedule.get("market_key") != facts["market_key"]
        or not 0 <= when - epoch(schedule["catalog_observed_at"]) < 21600
        or (schedule["quote"] == "CHF") != (legs == 1)
        or not all(isinstance(s, str) and s for s in basis)
        or not all(type(r) in (float, int) and math.isfinite(r) and 0 <= r < 10000 for r in rates)
        or date.fromisoformat(schedule["schedule_checked"]) > date.fromisoformat(stamp(when)[:10])):
        raise ValueError("tarifa_archivada_invalida")
    return rates


def venue_flow(snapshot, side, qty, rates, prior_bid_use=None):
    """Signed CHF cents, fees, and the native/FX liquidity consumed by this arm."""
    if not qty:
        return 0, 0, {}
    book, _, legs, data, cap = snapshot
    key = data["market_key"]
    venue, _, pair = key.partition(":")
    expected_source = f"{venue} · {pair}"
    if data["fx_book"]:
        expected_source += " × Kraken " + FX[data["quote"]]
    if data["source"] != expected_source or bool(data["fx_book"]) != (data["quote"] != "CHF"):
        raise ValueError("origen_del_libro_incompatible")
    rules = data.get("lot_rules") or {}
    fx = data["fx_book"]
    for level in ([rules, rules.get("fx_rules") or {}] if fx else [rules]):
        if (not all(D(str(level.get(k) or 0)) > 0 for k in ("quantity_step", "min_quantity", "min_quote"))
            or not 0 <= data["captured_at"] - level["catalog_observed_at"] < 21600):
            raise ValueError("lotes_sin_evidencia_vigente")
    meta = {**rules, "quote": data["quote"], "native_depth": data["native_book"], "fx_depth": fx}
    units = int(qty * SCALE)
    try:
        conversion = check_market_lot(meta, side, units)
    except Denied as exc:
        raise ValueError("minimo_o_paso_incompatible") from exc
    touch = "ask" if side == "buy" else "bid"
    uses = {key: (D(data["native_book"][touch]), qty)}
    if conversion:
        instrument = conversion["market_key"]
        if instrument not in cap:
            raise ValueError("tramo_fx_incompatible")
        uses[instrument] = (D(fx[touch]), D(conversion["quantity"]))
    for instrument, (price, demand) in uses.items():
        old_price, used = (prior_bid_use or {}).get(instrument, (None, 0))
        if demand + (used if price == old_price else 0) > cap[instrument]:
            raise ValueError("profundidad_insuficiente_tras_redondeo")
    settled = D(conversion["settlement_chf"]) if conversion else None
    _, gross, paper_fee = amount(book, side, units, legs=legs, settled_chf=settled)
    fee = max(paper_fee, reserved_fee_cents(gross, rates))
    if gross < MIN_GROSS_CENTS or (side == "sell" and gross <= fee):
        raise ValueError("nominal_insuficiente")
    return (gross if side == "sell" else -gross) - fee, fee, uses


def venue_pair(side, baseline, with_qpu, opening, closing_book, rates):
    common = max(baseline, with_qpu)
    reference, _, _ = venue_flow(opening, side, common, rates)
    capital = abs(reference)
    def result(qty):
        first, fee1, used = venue_flow(opening, side, qty, rates)
        held = qty if side == "buy" else common - qty
        last, fee2, _ = venue_flow(closing_book, "sell", held, rates,
                                   prior_bid_use=used if side == "sell" else None)
        return first + last - (capital if side == "sell" else 0), fee1 + fee2
    x, fx = result(baseline)
    y, fy = result(with_qpu)
    return capital, x, y, fx, fy, opening[2]


def summarize_sides(sides):
    comparison = {}
    for side, values in sides.items():
        capital, x, y, fx, fy, _ = map(sum, zip(*values, strict=True))
        n = len(values)
        comparison[side] = {
            "pares": n,
            "de_dos_tramos": sum(row[-1] == 2 for row in values),
            "presupuesto_medio_chf": round(capital / (100 * n), 4),
            "comite_medio_chf": round(x / (100 * n), 4),
            "qpu_medio_chf": round(y / (100 * n), 4),
            "efectivo_medio_chf": 0,
            "diferencia_media_chf": round((y - x) / (100 * n), 4),
            "diferencia_ponderada_pb": round((y - x) * 10000 / capital, 3),
            "comision_media_comite_chf": round(fx / (100 * n), 4),
            "comision_media_qpu_chf": round(fy / (100 * n), 4),
        }
    return comparison


def prospective(secondary, wallet, known, cutoff, *, since=0, review=None, verified_decisions=None):
    cutoff = min(cutoff, time.time())
    if review is None:
        review = RegisteredReview()
    if not secondary.execute(
        "SELECT 1 FROM sqlite_master WHERE name='physical_forward' AND type='table'"
    ).fetchone():
        return None
    cursor = secondary.execute(
        "SELECT * FROM physical_forward WHERE decision_at>=? AND decision_at<=? ORDER BY decision_at,market,side",
        (since, cutoff),
    )
    counts = Counter()
    unavailable = Counter()
    sides = {}
    venue_sides, venue_excluded, days, jobs = {}, Counter(), set(), set()
    for row in cursor:
        counts["decisiones_registradas"] += 1
        key, side, when, horizon = (
            row["market"],
            row["side"],
            row["decision_at"],
            row["close_at"],
        )
        try:
            if verified_decisions is not None and (row["job"], key, side, when) not in verified_decisions:
                raise ValueError("decision_central_sin_conciliar")
            facts = json.loads(row["facts"])
            proof = known.get((row["job"], key))
            if (
                not proof
                or facts["accepted"] is not True
                or facts["same_input"] is not True
                or proof["target_pct"] != facts["target_pct"]
                or proof["backend"] != facts["backend"]
                or facts["job_id"] != row["job"]
                or facts["market_key"] != key
                or facts["side"] != side
                or (facts.get("baseline_sizing_version") == 2 and facts.get("input_hash") != proof["hash"])
                or abs(epoch(facts["known_at"]) - proof["known"]) > 0.001
                or abs(epoch(facts["expires_at"]) - proof["expires"]) > 0.001
                or not proof["known"] <= when < proof["expires"]
                or horizon != (math.floor(when / BAR) + 1) * BAR
            ):
                raise ValueError("dictamen_sin_correspondencia")
            baseline = quantity(facts["quantity_without_qpu"])
            with_qpu = quantity(facts["quantity_with_qpu"])
            if (
                None in (baseline, with_qpu)
                or not max(baseline, with_qpu) > 0
                or side not in ("buy", "sell")
            ):
                raise ValueError("cantidades_no_comparables")
            if any(
                n * SCALE != (n * SCALE).to_integral() for n in (baseline, with_qpu)
            ):
                raise ValueError("cantidad_no_reproducible")
            if cutoff < horizon + EXIT_GRACE:
                counts["horizontes_pendientes"] += 1
                continue
            counts["horizontes_maduros"] += 1
            registered = (facts.get("baseline_sizing_version") == 2
                          and review.observe_decision(proof["known"], when, horizon + EXIT_GRACE, cutoff, facts))
            reserved = registered and cutoff < END
            opening = forward_book(
                row,
                "entry",
                math.nextafter(when, math.inf),
                math.nextafter(horizon, -math.inf),
                side,
                wallet,
                key,
            )
            closing_book = forward_book(
                row,
                "exit",
                horizon,
                min(cutoff, horizon + EXIT_GRACE),
                "sell",
                wallet,
                key,
            )
            entry, entry_size, legs = opening[:3]
            exit, exit_size, last_legs = closing_book[:3]
            terms = facts["costs"]
            if not (
                terms["version"] == 2
                and legs == last_legs == terms["execution_legs"]
                and D(terms["fee_rate"]) == FEE
                and D(terms["min_fee_chf"]) * 100 == MIN_FEE_CENTS
                and D(terms["slippage_rate"]) == SLIPPAGE
            ):
                raise ValueError("costes_distintos_del_modelo_archivado")
            # FX sales round down to whole lots. The older continuous-depth
            # model can reject an executable sale, so evaluate each model independently.
            try:
                rates = venue_rates(facts, when, legs)
                result = venue_pair(side, baseline, with_qpu, opening, closing_book, rates)
                if reserved:
                    counts["pares_por_plaza_reservados"] += 1
                else:
                    venue_sides.setdefault(side, []).append(result)
                days.add(stamp(when)[:10])
                jobs.add(row["job"])
                if registered:
                    review.record(row["job"], proof["known"], when, horizon + EXIT_GRACE, result)
            except (ValueError, KeyError, TypeError, ArithmeticError) as err:
                reason = str(err) if isinstance(err, ValueError) and str(err).isidentifier() else "expediente_incompleto"
                venue_excluded[reason] += 1
            common = max(baseline, with_qpu)
            exit_needed = (
                common if side == "buy" else max(common - baseline, common - with_qpu)
            )
            if entry_size < common or exit_size < exit_needed:
                raise ValueError("profundidad_insuficiente")
            if side == "buy":
                x, fx = cents_result(baseline, entry, exit, legs)
                y, fy = cents_result(with_qpu, entry, exit, legs)
                _, gross, fee = amount(entry, "buy", int(common * SCALE), legs=legs)
                capital = gross + fee
            else:
                # Both start with the same inventory. Cash is its immediate net
                # liquidation; each arm sells its decision size now and its remainder at exit.
                capital, _ = sale(common, entry, legs)
                x, fx = sale_comparison(baseline, common, entry, exit, capital, legs)
                y, fy = sale_comparison(with_qpu, common, entry, exit, capital, legs)
            if capital <= 0:
                raise ValueError("nominal_insuficiente")
            if reserved:
                counts["pares_coste_motor_reservados"] += 1
            else:
                sides.setdefault(side, []).append((capital, x, y, fx, fy, legs))
        except (ValueError, TypeError, KeyError, ArithmeticError) as err:
            # Never include arbitrary private raw source text from parse errors.
            tag = (
                str(err)
                if isinstance(err, ValueError) and str(err).isidentifier()
                else "datos_o_costes_no_verificables"
            )
            unavailable[tag] += 1
    if not counts:
        return None
    return {
        "cobertura": dict(counts),
        "sin_valoracion": dict(unavailable),
        "por_lado": summarize_sides(sides),
        "costes_por_plaza": {
            "por_lado": summarize_sides(venue_sides),
            "dias_utc": len(days),
            "trabajos_fisicos": len(jobs),
            "exclusiones": dict(venue_excluded),
        },
        "modelo_costes": 2,
    }


def run(directory, cutoff):
    cutoff = min(cutoff, time.time())
    stage = Counter()
    no = Counter()
    quotes = Counter()
    context = []
    observations = []
    pairs = []
    identities = []
    directory = Path(directory)
    with ExitStack() as stack:
        qpu, secondary, wallet = [
            stack.enter_context(closing(readonly(directory / name)))
            for name in (
                "qpu-evidence.sqlite3",
                "universe-strategy.sqlite3",
                "paper_v2.sqlite3",
            )
        ]
        jobs, known = approvals(qpu, cutoff)
        review = RegisteredReview()
        forward = prospective(secondary, wallet, known, cutoff, review=review)
        seen = set()
        windows = set()
        for r in secondary.execute(
            """SELECT job,market,side,outcome,last_at,payload FROM physical_decisions WHERE last_at<=?
            ORDER BY last_at,job,market,side,outcome""",
            (cutoff,),
        ):
            stage["registros_de_reanalisis"] += 1
            key = r["market"]
            mark = (r["job"], key)
            proof = known.get(mark)
            try:
                p = json.loads(r["payload"])
                if not isinstance(p, dict):
                    raise TypeError("Recibo incompleto")
                at = epoch(r["last_at"])
                measured = epoch(p["known_at"])
                expiry = epoch(p["expires_at"])
            except ValueError, TypeError, KeyError, OverflowError:
                no["recibo_sin_trazabilidad_temporal"] += 1
                continue
            if (
                not proof
                or p.get("accepted") is not True
                or p.get("same_input") is not True
                or p.get("target_pct") != proof["target_pct"]
                or p.get("job_id") != r["job"]
                or p.get("market_key") != key
                or p.get("backend") != proof["backend"]
                or p.get("side") != r["side"]
                or p.get("outcome") != r["outcome"]
                or abs(measured - proof["known"]) > 0.001
                or abs(expiry - proof["expires"]) > 0.001
                or not proof["known"] <= at < proof["expires"]
            ):
                no["sin_medicion_aceptada_coincidente_y_vigente"] += 1
                continue
            stage["coincidencias_fisicas_en_ventana"] += 1
            if "quantity_without_qpu" in p:
                # This schema is written only by the new multi-leg release.
                # Its outcomes belong exclusively to the prospective cohort.
                no["evaluacion_de_la_version_prospectiva"] += 1
                continue
            if r["outcome"] == "ya_ejecutada":
                no["repeticion_de_una_decision_ejecutada"] += 1
                continue
            if r["side"] != "buy":
                reason = (
                    "venta_sin_tamano_independiente_del_dictamen"
                    if r["side"] == "sell"
                    else "sin_orden_de_compra_o_venta"
                )
                no[reason] += 1
                continue
            before, after = (
                quantity(p.get("quantity_before_qpu")),
                quantity(p.get("quantity_after_qpu")),
            )
            if before is None or before <= 0:
                no["sin_tamano_de_comite_anterior"] += 1
                continue
            if r["outcome"] == "qpu_objetivo_cero" and proof["target_pct"] == 0:
                after = D(0)
            if after is None or after > before:
                no["sin_tamano_posterior_comparable"] += 1
                continue
            if any(x * SCALE != (x * SCALE).to_integral() for x in (before, after)):
                no["tamano_fuera_de_precision_del_motor"] += 1
                continue
            if mark in seen:
                no["repeticion_del_mismo_trabajo_y_mercado"] += 1
                continue
            seen.add(mark)
            boundary = (math.floor(at / BAR) + 1) * BAR
            if (key, boundary) in windows:
                no["mismo_producto_y_horizonte"] += 1
                continue
            windows.add((key, boundary))
            stage["comparaciones_de_tamano_pareadas"] += 1
            if after == 0:
                stage["compras_vetadas"] += 1
            ident = hashlib.sha256(
                json.dumps(
                    [*mark, r["side"], at, str(before), str(after)],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            identities.append(ident)
            event = {"key": key, "at": at, "before": before, "after": after}
            observations.append(event)
            # Two *post*-decision closes. This separate native-currency indicator
            # measures direction only, with neither BTC->CHF parity nor price fills implied.
            future = secondary.execute(
                """SELECT close_at,close_price,known FROM bars WHERE market=? AND
                 close_at IN (?,?) AND known<=? AND known>=close_at ORDER BY close_at""",
                (key, boundary, boundary + BAR, cutoff),
            ).fetchall()
            if len(future) == 2 and all(
                math.isfinite(r["close_price"]) and r["close_price"] > 0 for r in future
            ):
                change = (future[1]["close_price"] / future[0]["close_price"] - 1) * 100
                context.append((change, float(after / before) * change))
            pair, reason = compare_event(wallet, event, cutoff)
            if reason:
                quotes[reason] += 1
            else:
                pairs.append(pair)
        stage["trabajos_fisicos_completados"] = jobs
        stage["dictamenes_mercado_trabajo_aceptados"] = len(known)
        stage[
            "de_ellos_libros_centrales_sin_tamano_pareado_en_el_diario_secundario"
        ] = sum(p["core"] for p in known.values())
        stage["horizontes_maduros"] = sum(
            (math.floor(o["at"] / BAR) + 1) * BAR + EXIT_GRACE <= cutoff
            for o in observations
        )

    def mean_chf(k):
        return round(sum(p[k] for p in pairs) / len(pairs) / 100, 4) if pairs else None

    def basis_points(key):
        return (
            round(
                10000
                * sum(p[key] for p in pairs)
                / sum(p["initial_cents"] for p in pairs),
                3,
            )
            if pairs
            else None
        )

    native_com = [x[0] for x in context]
    native_qpu = [x[1] for x in context]

    def avg(values):
        return round(sum(values) / len(values), 5) if values else None

    venue_count = (
        sum(side["pares"] for side in forward["costes_por_plaza"]["por_lado"].values())
        + forward["cobertura"].get("pares_por_plaza_reservados", 0)
        if forward else 0
    )
    return {
        **({"estudio_prospectivo": forward} if forward else {}),
        "corte_utc": stamp(cutoff),
        "revision_prerregistrada_por_plaza": review.result(cutoff),
        "huella_cohorte": hashlib.sha256("|".join(identities).encode()).hexdigest(),
        "cobertura": dict(stage),
        "exclusiones_de_cohorte": dict(no),
        "pares_sin_valoracion": dict(quotes),
        "comparacion_chf": {
            "pares_con_dos_libros": len(pairs),
            "presupuesto_inicial_medio_comun_chf": mean_chf("initial_cents"),
            "rendimiento_ponderado_con_qpu_pb": basis_points("hardware"),
            "rendimiento_ponderado_solo_comite_pb": basis_points("committee"),
            "rendimiento_ponderado_efectivo_pb": 0,
            "resultado_medio_con_qpu_chf": mean_chf("hardware"),
            "resultado_medio_solo_comite_chf": mean_chf("committee"),
            "resultado_efectivo_chf": 0,
            "diferencia_media_qpu_menos_comite_chf": mean_chf("diff"),
            "comision_media_con_qpu_chf": mean_chf("fees_hardware"),
            "comision_media_solo_comite_chf": mean_chf("fees_committee"),
            "demora_media_entrada_segundos": round(
                sum(p["entry_delay_s"] for p in pairs) / len(pairs), 2
            )
            if pairs
            else None,
            "demora_media_salida_segundos": round(
                sum(p["exit_delay_s"] for p in pairs) / len(pairs), 2
            )
            if pairs
            else None,
        },
        "contexto_cierres_nativos": {
            "pares_de_cierres_posteriores": len(context),
            "subidas": sum(x > 0 for x in native_com),
            "bajadas": sum(x < 0 for x in native_com),
            "sin_cambio": sum(x == 0 for x in native_com),
            "mediana_cambio_pct": round(median(native_com), 5) if context else None,
            "cambio_bruto_medio_solo_comite_pct": avg(native_com),
            "cambio_bruto_medio_con_qpu_pct": avg(native_qpu),
            "cambio_bruto_efectivo_pct": 0,
            "diferencia_media_qpu_menos_comite_puntos_pct": avg(
                [q - c for c, q in context]
            ),
        },
        "inferencia": (
            f"Pares valorados en el análisis retrospectivo: {len(pairs)}. "
            f"Pares prospectivos con dimensionamiento independiente, lotes y costes por plaza: {venue_count}. "
            "La selección de mercados, los trabajos compartidos y la cobertura condicionan la interpretación."
        ),
        "metodo": [
            "Una observación por trabajo, mercado y horizonte. Se usa la hora de la última observación certificada de cada fila y se excluyen cantidades ambiguas.",
            "Cada escenario parte del mismo efectivo suficiente para el tamaño del comité. La rama física deja en efectivo la fracción vetada. El efectivo de referencia no devenga intereses durante el horizonte.",
            "Entrada al primer libro CHF archivado después de la decisión y antes del próximo cierre de 5 minutos. Salida al primero archivado desde ese cierre hasta 60 segundos después. Se buscan recibos y marcas de valoración fechadas. Se descuenta el volumen consumido hasta ese instante en el mismo nivel histórico de ambas patas, incluso si pudo haberse repuesto.",
            "El modelo retrospectivo compra al ask y vende al bid en CHF con deslizamiento del 0,05 % por lado, comisión del 0,10 % y mínimo de 0,05 CHF por lado. El prospectivo conserva las reglas y tarifas por plaza disponibles al observar las órdenes.",
            "Cada par de cierres oficiales consecutivos empieza en el primer cierre posterior a la decisión. Por cada 100 unidades de la moneda cotizada se calcula el cambio bruto que correspondería a las dos exposiciones y a efectivo. Son índices de cierre sin información sobre puntas, conversión, comisiones ni posibilidad de ejecución. Las observaciones con libros archivados o posiciones valoradas son selectivas.",
            "En el estudio retrospectivo se omiten ventas cuyo tamaño previo ya incorporaba límites físicos. El prospectivo registra ventas por separado. Los promedios describen estas observaciones.",
            "Algunas filas del diario actualizan su última observación. Para repetir exactamente el recibo se requiere el mismo corte y una copia de lectura de las tres bases tomada en ese momento.",
        ],
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data", type=Path, required=True)
    cli.add_argument("--as-of", help="Fecha UTC u offset explícito")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    at = datetime.fromisoformat(args.as_of) if args.as_of else None
    if at is not None and at.tzinfo is None:
        cli.error("Se requiere huso horario")
    report = run(args.data, at.timestamp() if at else time.time())
    args.output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
