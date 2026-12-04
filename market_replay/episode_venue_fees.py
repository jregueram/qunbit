"""Reconcile paper charges and a frozen reserve sensitivity by venue and closed episode."""

import argparse
import json
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime
from fractions import Fraction
from pathlib import Path
from statistics import median

from market_replay.episode_btc_reference import CAPTURE, SNAPSHOT, verified_file
from market_replay.episode_fx_attribution import observations
from market_replay.paper_fill_sides import frozen_values_match
from paper_trading.entry_fees import kraken_leg
from paper_trading.fee_sensitivity import fee_scenario
from paper_trading.v2_sizing import paper_fee
from scripts.morning_paper import ro


def apportioned(gross, rates):
    """Round exactly with rational arithmetic, independently of the Decimal in the engine."""
    accrued = 0
    amounts = []
    for bps in rates:
        charge = (
            Fraction(gross + accrued) * max(Fraction(10), Fraction(str(bps))) / 10000
        )
        cents = max(5, -(-charge.numerator // charge.denominator))
        amounts.append(cents)
        accrued += cents
    return amounts


def charged_count(gross, charged, declared, route_size):
    counts = range(1, route_size + 1) if declared is None else [declared]
    matches = [
        n
        for n in counts
        if n in range(1, route_size + 1) and paper_fee(gross, n) == charged
    ]
    return matches[0] if len(matches) == 1 else None


def row_evidence(receipt, fee, route, at, gross):
    keys = [key for key in route if key]
    count = charged_count(gross, fee, receipt.get("execution_legs"), len(keys))
    result = {
        "keys": keys,
        "paper_legs": count,
        "gross": gross,
        "fee": fee,
        "side": receipt["side"],
        "at": at,
        "provenance": [],
    }
    schedule = fee_scenario(receipt, gross)
    if not schedule:
        return result
    rates = schedule["per_side_bps"]
    if len(rates) != len(keys):
        raise ValueError("La reserva contradice la ruta ejecutada")
    booked = schedule["origin"] == "recorded_at_fill"
    try:
        checked = date.fromisoformat(schedule["schedule_checked"])
    except TypeError, ValueError:
        return result
    if booked and checked > datetime.fromtimestamp(at, UTC).date():
        return result
    amounts = apportioned(gross, rates)
    if sum(amounts) != schedule["fee_cents"]:
        raise ValueError(
            "La comisión alternativa no reconcilia con el modelo registrado"
        )
    result["alternative"] = amounts
    for idx, (market, basis, rate) in enumerate(
        zip(keys, schedule["basis"], rates, strict=True)
    ):
        venue = market.split(":", 1)[0]
        base, quote = (
            (receipt["asset"], receipt.get("quote_currency"))
            if idx == 0
            else (receipt.get("quote_currency"), "CHF")
        )
        if not booked:
            category = "reconstruida"
        elif venue == "mexc" and basis == "mexc_public_symbol_taker":
            category = "tasa_publica_del_par"
        elif (
            venue == "kraken"
            and base
            and quote
            and (rate, basis) == kraken_leg(base, quote)
        ):
            category = "tabla_publica_de_nivel"
        elif basis.startswith("stress_"):
            category = "reserva_de_estres_archivada"
        else:
            category = "otra_reserva_archivada"
        result["provenance"].append(
            (market, category, checked.isoformat(), basis, rate)
        )
    return result


def cases(snapshot, cohort, wallet):
    fills = {
        f"{f['origen']}/{f['secuencia']}": f for f in snapshot["recibos_normalizados"]
    }
    seen = set()
    for case in cohort["cases"]:
        rows = []
        for ref, at, side, qty, mid in case["events"]:
            f = fills[ref]
            row = wallet.execute(
                "SELECT * FROM market_fills WHERE rowid=?", (f["secuencia"],)
            ).fetchone()
            if not row or ref in seen or f["origen"] != "ampliados":
                raise ValueError("Recibo duplicado o ausente")
            seen.add(ref)
            receipt = json.loads(row["receipt"])
            route, n, fx, _ = observations(f, receipt)
            order_id = "M-" + row["request_id"]
            if (
                not frozen_values_match(f, row, row["wallet_asset"], receipt["book"])
                or (receipt["id"], receipt["order_id"], route[0], receipt["origin"])
                != (order_id, order_id, row["market_key"], row["origin"])
                or (row["at"], row["side"], row["units"], n.mid * fx.mid)
                != (at, side, qty, Fraction(mid))
            ):
                raise ValueError("Cambió la identidad de la ejecución")
            rows.append(row_evidence(receipt, row["fee"], route, at, row["gross"]))
        yield rows, case["net_cents"]


def distribution(values):
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "ganancias": sum(n > 0 for n in values),
        "perdidas": sum(n < 0 for n in values),
        "empates": values.count(0),
        "min": min(values),
        "mediana": median(values),
        "max": max(values),
    }


def analyze(data, *, per_pair=False):
    by_venue = defaultdict(Counter)
    coverage = Counter()
    reasons = defaultdict(Counter)
    receipts = defaultdict(Counter)
    group_values = defaultdict(lambda: defaultdict(list))
    fees_per_fill = defaultdict(lambda: defaultdict(list))
    provenance = Counter()
    dates = {}
    total = Counter()
    for rows, net in data:
        if len({tuple(r["keys"]) for r in rows}) != 1:
            raise ValueError("La ruta del episodio cambió")
        route = rows[0]["keys"]
        venue = route[0].split(":", 1)[0]
        m = Counter(episodios=1)
        complete = True
        for r in rows:
            gross, fee = r["gross"], r["fee"]
            for k in (venue, "total"):
                fees_per_fill[k]["paper"].append(fee)
            m["fills"] += 1
            m["patas_de_ruta"] += len(route)
            m["nominal_centimos"] += gross
            m["bruto_centimos"] += (1 if r["side"] == "sell" else -1) * gross
            m["paper_centimos"] += fee
            n = r["paper_legs"]
            m[f"cargos_compatibles_{n or 'indeterminado'}_patas"] += 1
            m[
                "paper_principal_centimos"
                if n == len(route)
                else "paper_sin_desglose_centimos"
            ] += fee // n if n == len(route) else fee
            if n == len(route) == 2:
                m["paper_conversion_centimos"] += fee // 2
            if "alternative" not in r:
                complete = False
                continue
            fees = r["alternative"]
            for k in (venue, "total"):
                fees_per_fill[k]["reserva"].append(sum(fees))
            categories = [p[1] for p in r["provenance"]]
            public = {"tasa_publica_del_par", "tabla_publica_de_nivel"}
            public_legs = sum(c in public for c in categories)
            recorded = all(c != "reconstruida" for c in categories)
            kind = "tabla_archivada" if recorded else "reconstruida"
            s = receipts[(venue, kind)]
            s.update(fills=1, paper_centimos=fee, reserva_centimos=sum(fees))
            m["fills_reserva_completa"] += 1
            m["fills_con_tabla_archivada"] += int(recorded)
            m["fills_todas_patas_referencia_publica"] += int(public_legs == len(route))
            m["patas_con_referencia_publica"] += public_legs
            m["reserva_principal_centimos"] += fees[0]
            m["reserva_conversion_centimos"] += sum(fees[1:])
            if public_legs == len(route):
                s = receipts[(venue, "referencia_publica_completa")]
                s.update(fills=1, paper_centimos=fee, reserva_centimos=sum(fees))
            for idx, (key, category, checked, basis, bps) in enumerate(r["provenance"]):
                coverage[category] += 1
                reasons[(venue, "principal" if idx == 0 else "conversion")][
                    category
                ] += 1
                if per_pair:
                    identity = (key, category, checked, basis, bps)
                    provenance[identity] += 1
                    first, last = dates.get(identity, (r["at"], r["at"]))
                    dates[identity] = min(first, r["at"]), max(last, r["at"])
        if m["bruto_centimos"] - m["paper_centimos"] != net:
            raise ValueError("El neto contable del episodio no concilia")
        m["neto_paper_centimos"] += net
        for k in (venue, "total"):
            group_values[k]["paper"].append(net)
            group_values[k]["antes_comisiones"].append(m["bruto_centimos"])
        if complete:
            alt = (
                m["bruto_centimos"]
                - m["reserva_principal_centimos"]
                - m["reserva_conversion_centimos"]
            )
            m["neto_reserva_episodios_completos_centimos"] = alt
            m["episodios_con_reserva_completa"] = 1
            for k in (venue, "total"):
                group_values[k]["reserva"].append(alt)
        by_venue[venue].update(m)
        total.update(m)
    output = {
        "por_plaza": dict(by_venue),
        "total": total,
        "cobertura_por_pata": coverage,
        "cobertura_por_plaza_y_pata": {
            " / ".join(k): v for k, v in sorted(reasons.items())
        },
        "costes_por_procedencia": {
            " / ".join(k): v for k, v in sorted(receipts.items())
        },
        "distribucion_neto_centimos": {
            k: {
                branch: distribution(values.get(branch, []))
                for branch in ("antes_comisiones", "paper", "reserva")
            }
            for k, values in sorted(group_values.items())
        },
        "comision_por_fill_centimos": {
            venue: {
                k: {"n": len(v), "min": min(v), "mediana": median(v), "max": max(v)}
                for k, v in branches.items()
            }
            for venue, branches in sorted(fees_per_fill.items())
        },
    }
    if per_pair:
        output["procedencia_por_producto"] = [
            {
                "producto": key,
                "clase": kind,
                "fecha_tabla": day,
                "origen": basis,
                "puntos_basicos": bps,
                "patas": n,
                "primer_recibo_utc": datetime.fromtimestamp(
                    dates[key, kind, day, basis, bps][0], UTC
                ).isoformat(),
                "ultimo_recibo_utc": datetime.fromtimestamp(
                    dates[key, kind, day, basis, bps][1], UTC
                ).isoformat(),
            }
            for (key, kind, day, basis, bps), n in sorted(provenance.items())
        ]
    return output


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data", type=Path, default=Path("data"))
    p.add_argument("--por-par", action="store_true")
    args = p.parse_args()
    snap = verified_file(args.data / "cartera-paridad-20261203-190242.json", SNAPSHOT)
    cohort = verified_file(
        args.data / "btc-referencia-final-episodios-190242.json", CAPTURE
    )
    with closing(ro(args.data / "qunbit-v02" / "paper_v2.sqlite3")) as db:
        db.execute("BEGIN")
        report = analyze(cases(snap, cohort, db), per_pair=args.por_par)
    total = report["total"]
    if (
        total["episodios"],
        total["fills"],
        total["paper_centimos"],
        total["neto_paper_centimos"],
    ) != (35, 182, 2041, -13853):
        raise ValueError("Los episodios o los flujos difieren del corte")
    print(json.dumps(report, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
