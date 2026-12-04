"""Attribute frozen closed spot episodes to identifiable opening decisions and subsequent additions."""

import argparse
import json
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from fractions import Fraction
from pathlib import Path

from market_replay.episode_btc_reference import CAPTURE, SNAPSHOT, verified_file
from market_replay.episode_fx_attribution import observations
from market_replay.paper_fill_sides import EPSILON_S, frozen_values_match, vote_status
from paper_trading.buy_inputs import extended_inputs, verify
from paper_trading.universe_strategy import automatic_id
from paper_trading.v2_market import SCALE
from scripts.morning_paper import ro


def identify(fill, receipt, attempt, proof):
    """Only label an automatic buy when its prior vote, attempt and independently replayed inputs agree."""
    try:
        return match_decision(fill, receipt, attempt, proof)
    except ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError:
        return "evidencia_malformada", None


def match_decision(fill, receipt, attempt, proof):
    market, request, at = fill["market_key"], fill["request_id"], fill["at"]
    if fill["origin"] != "automatic":
        return "origen_manual", None
    expected_order = "M-" + request
    if fill["side"] != "buy" or (receipt["id"], receipt["order_id"]) != (
        expected_order,
        expected_order,
    ):
        return "identidad_de_recibo_incompatible", None
    vote = receipt.get("committee") or {}
    if vote_status(vote, market, "buy", at) not in ("prior", "same_instant"):
        return "decision_sin_identidad_o_fuera_de_plazo", None
    if not attempt or (
        attempt["id"],
        attempt["market"],
        attempt["side"],
        attempt["status"],
    ) != (request, market, "buy", "executed"):
        return "intento_sin_coincidencia", None
    if not vote["decision_at"] - EPSILON_S <= attempt["at"] <= at + EPSILON_S:
        return "intento_fuera_de_secuencia", None
    recorded = json.loads(attempt["receipt"])
    if (
        recorded != (receipt.get("quantum") or vote)
        or (recorded.get("committee") or recorded) != vote
    ):
        return "decision_distinta_entre_diarios", None
    if (
        vote.get("veto")
        or not 0 < vote.get("data_at", 0) <= vote["decision_at"]
        or attempt["job"] != (receipt.get("quantum") or {}).get("job_id")
    ):
        return "decision_inconsistente", None
    fp = vote.get("input_hash")
    if fp and automatic_id(market, fp, "buy") != request:
        return "huella_incompatible_con_id", None
    signal = vote.get("signal_evidence")
    if not signal or not signal.get("rule") or not signal.get("window"):
        return ("sin_regla_con_huella" if fp else "sin_regla_ni_huella"), None
    if not fp:
        return "regla_sin_huella", None
    if not proof or not verify(proof):
        return "regla_sin_entradas_reproducibles", None
    venue, symbol = market.split(":", 1)
    quote = receipt.get("quote_currency")
    expected_source = f"{venue} · {symbol} · cierres 5 min en {quote}"
    bars = proof["bars"]
    closes = signal.get("last_closes") or []
    if (
        not closes
        or bars[-len(closes) :]
        != [[c["close_at"], c["price"], c["known_at"]] for c in closes]
        or proof["route"] != "extended"
        or proof["hash_origin"] != "decision"
        or proof["asset"] != market
        or proof["order_id"] != receipt["order_id"]
        or abs(proof["filled_at"] - at) > EPSILON_S
        or proof["decision_at"] != vote["decision_at"]
        or proof["input_hash"] != fp
        or proof["source"] != signal["source"]
        or proof["source"] != expected_source
        or proof["quote"] != quote
        or quote != signal["quote_currency"]
        or any(
            proof[k] != signal[s]
            for k, s in (
                ("rule", "rule"),
                ("window", "window"),
                ("edge_pct", "rule_edge_pct"),
                ("book", "native_book"),
            )
        )
    ):
        return "entradas_distintas_de_la_decision", None
    return "regla_reproducida", f"{proof['rule']}/{proof['window']}"


def purchase_proof(receipt, journal, archive):
    if not (receipt.get("committee") or {}).get("signal_evidence"):
        return None
    if archive:
        found = [
            json.loads(v[0])
            for v in archive.execute(
                "SELECT payload FROM inputs WHERE json_extract(payload,'$.order_id')=?",
                (receipt["id"],),
            )
        ]
        if len(found) > 1:
            return None
        if found:
            return found[0]
    return extended_inputs(receipt, journal)


def capture(snapshot_path, selected_path, directory):
    snap, cohort = (
        verified_file(snapshot_path, SNAPSHOT),
        verified_file(selected_path, CAPTURE),
    )
    fills = {f"{r['origen']}/{r['secuencia']}": r for r in snap["recibos_normalizados"]}
    cases = []
    with ExitStack() as stack:

        def db(name):
            conn = stack.enter_context(closing(ro(directory / name)))
            conn.execute("BEGIN")
            return conn

        wallet, journal = db("paper_v2.sqlite3"), db("universe-strategy.sqlite3")
        archive = (
            db("buy-inputs.sqlite3")
            if (directory / "buy-inputs.sqlite3").is_file()
            else None
        )
        for case in cohort["cases"]:
            events = []
            for ref, at, side, qty, mid in case["events"]:
                f = fills[ref]
                row = wallet.execute(
                    "SELECT * FROM market_fills WHERE rowid=?", (f["secuencia"],)
                ).fetchone()
                if row is None:
                    raise ValueError("Falta el recibo de una operación congelada")
                receipt = json.loads(row["receipt"])
                route, n, fx, _ = observations(f, receipt)
                expected_id = "M-" + row["request_id"]
                if (
                    not frozen_values_match(
                        f, row, row["wallet_asset"], receipt["book"]
                    )
                    or (receipt["id"], receipt["order_id"], route[0], receipt["origin"])
                    != (expected_id, expected_id, row["market_key"], row["origin"])
                    or (row["at"], row["side"], row["units"], n.mid * fx.mid)
                    != (at, side, qty, Fraction(mid))
                    or abs(
                        Fraction(qty, SCALE) * Fraction(str(receipt["price_chf"])) * 100
                        - row["gross"]
                    )
                    > Fraction("1.00000001")
                ):
                    raise ValueError("Los recibos y los valores fijados no coinciden")
                event = {
                    "ref": ref,
                    "at": at,
                    "side": side,
                    "qty": qty,
                    "mid": mid,
                    "gross": row["gross"],
                    "fee": row["fee"],
                }
                if side == "buy":
                    a = journal.execute(
                        "SELECT * FROM attempts WHERE id=?", (row["request_id"],)
                    ).fetchone()
                    vote = receipt.get("committee") or {}
                    try:
                        other = json.loads(a["receipt"]) if a and a["receipt"] else {}
                        attempt_vote = other.get("committee") or other
                        proof = purchase_proof(receipt, journal, archive)
                        event["decision"] = identify(row, receipt, a, proof)
                        event["sin_regla_en_ambos"] = (
                            not (vote.get("signal_evidence") or {}).get("rule")
                            and not (attempt_vote.get("signal_evidence") or {}).get(
                                "rule"
                            )
                            and a is not None
                        )
                        if (
                            a is not None
                            and vote.get("decision_at") is not None
                            and attempt_vote != vote
                        ):
                            event["desfase_intento_distinto_s"] = (
                                a["at"] - vote["decision_at"]
                            )
                    except (
                        ArithmeticError,
                        AttributeError,
                        IndexError,
                        KeyError,
                        TypeError,
                        ValueError,
                    ):
                        event["decision"] = ("evidencia_malformada", None)
                events.append(event)
            cases.append(
                {"events": events, "net": case["net_cents"], "move": case["move"]}
            )
    return cases


def addition_class(choices):
    first, *adds = choices
    if not first:
        return "apertura_sin_acreditar"
    if not adds:
        return "una_compra_acreditada"
    if any(v is not None and v != first for v in adds):
        return "adicion_con_otra_regla"
    if None in adds:
        return "adicion_sin_acreditar"
    return "adiciones_misma_regla"


def summarize(cases):
    openings, additions = defaultdict(Counter), defaultdict(Counter)
    coverage, first_reasons, reproduced, total = (
        Counter(),
        Counter(),
        Counter(),
        Counter(),
    )
    paths = Counter()
    source_gaps = 0
    offsets = []
    seen = set()
    for case in cases:
        held, last, rules = 0, None, []
        metrics = Counter({"episodios": 1})
        for event in case["events"]:
            at, mid, qty = (
                Fraction(str(event["at"])),
                Fraction(event["mid"]),
                event["qty"],
            )
            if event["ref"] in seen or mid <= 0 or qty <= 0:
                raise ValueError("Identidad o cantidad de recibo no válida")
            seen.add(event["ref"])
            if last:
                prev_at, prev_mid = last
                if at < prev_at or (at == prev_at and prev_mid != mid) or not held:
                    raise ValueError("Trayectoria de inventario no válida")
                metrics["movimiento_a_medios_chf"] += Fraction(held, SCALE) * (
                    mid - prev_mid
                )
                metrics["exposicion_chf_segundos"] += (
                    Fraction(held, SCALE) * prev_mid * (at - prev_at)
                )
            gross = event["gross"]
            if event["side"] == "buy":
                status, label = event["decision"]
                coverage[status] += 1
                if label:
                    reproduced[label] += 1
                if not rules:
                    first_reasons[status] += 1
                source_gaps += bool(event.get("sin_regla_en_ambos"))
                if "desfase_intento_distinto_s" in event:
                    offsets.append(event["desfase_intento_distinto_s"])
                rules.append(label)
                held += qty
                metrics["compras"] += 1
                metrics["nominal_compras_centimos"] += gross
                metrics["antes_comision_centimos"] -= gross
            elif event["side"] == "sell":
                held -= qty
                metrics["ventas"] += 1
                metrics["antes_comision_centimos"] += gross
            else:
                raise ValueError("Lado de operación desconocido")
            if held < 0:
                raise ValueError("Venta anterior a su inventario")
            metrics["comisiones_centimos"] += event["fee"]
            last = at, mid
        metrics["neto_centimos"] = (
            metrics["antes_comision_centimos"] - metrics["comisiones_centimos"]
        )
        if (
            held
            or not rules
            or metrics["neto_centimos"] != case["net"]
            or metrics["movimiento_a_medios_chf"] != Fraction(case["move"])
        ):
            raise ValueError("La atribución del episodio no concilia")
        openings[rules[0] or "sin_acreditar"].update(metrics)
        additions[addition_class(rules)].update(metrics)
        if any(rules):
            paths[" → ".join(r or "sin_acreditar" for r in rules)] += 1
        total.update(metrics)

    def public(c):
        return {
            k: round(float(v), 6) if isinstance(v, Fraction) else v
            for k, v in c.items()
        }

    return {
        "compras_por_evidencia": dict(coverage),
        "aperturas_por_evidencia": dict(first_reasons),
        "compras_reproducidas_por_regla": dict(reproduced),
        "trayectorias_con_alguna_regla": dict(paths),
        "compras_sin_regla_en_ambos_diarios": source_gaps,
        "intentos_y_votos_discrepantes": len(offsets),
        "desfase_intentos_discrepantes_min_max_s": [min(offsets), max(offsets)]
        if offsets
        else None,
        "por_regla_de_apertura": {k: public(c) for k, c in sorted(openings.items())},
        "por_adicion": {k: public(c) for k, c in sorted(additions.items())},
        "total": public(total),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    report = summarize(capture(args.snapshot, args.selection, args.directory))
    t = report["total"]
    if (
        t["episodios"] != 35
        or t["compras"] + t["ventas"] != 182
        or t["neto_centimos"] != -13853
    ):
        raise ValueError("La población difiere del protocolo")
    print(json.dumps(report, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
