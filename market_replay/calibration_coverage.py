"""Reconcile point-in-time entry blocks and bound missing paper exit returns."""

import argparse
import hashlib
import json
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D
from math import prod
from pathlib import Path

from backend.verdicts import readonly
from paper_trading.entry_calibration import COST_EVIDENCE, HORIZON
from paper_trading.market_orders import FX, converted
from paper_trading.qpu_forward import EXIT_GRACE, depth
from paper_trading.v2_market import SCALE
from paper_trading.v2_sizing import FEE, MIN_FEE_CENTS, SLIPPAGE, reserved_fee_cents

CUTOFF = datetime(2026, 12, 3, 18, 42, tzinfo=UTC).timestamp()
ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "docs/COBERTURA_CALIBRADOR_PROTOCOLO.md"


def bps(gain, capital):
    if capital <= 0:
        raise ValueError("Missing or nonpositive entry capital")
    return D(10000) * gain / capital


def number(value):
    return None if value is None else round(float(value), 5)


def rounded_ceiling(value):
    return float(value.quantize(D("0.00001"), rounding=ROUND_CEILING))


def bid_ceiling(probe):
    """Upper bound on a full same-instant liquidation against this static visible book."""
    at, due = probe["exit_at"], probe["due"]
    record, entry, facts = probe["exit"], probe["entry"], probe["facts"]
    if (
        probe["reason"] != "profundidad_salida"
        or not record
        or at is None
        or not due <= at <= due + EXIT_GRACE
        or record.get("captured_at") != at
    ):
        return None, "sin_observacion_de_profundidad_en_plazo"
    if (
        record.get("market_key") != probe["market"]
        or entry.get("market_key") != probe["market"]
        or entry.get("quote") != record.get("quote")
        or record.get("bbo_available") is not False
    ):
        return None, "mercado_o_estado_no_acreditado"
    try:
        native = depth(record["native_book"])
        fx = depth(record["fx_book"]) if record["fx_book"] else None
        books = [native, fx] if fx else [native]
        legs = len(books)
        if (
            depth(record["book"]) != converted(native, fx)
            or facts["legs"] != legs
            or not all(b.current(at) and due <= b.received_at <= at for b in books)
            or record["first_received"] != min(b.received_at for b in books)
        ):
            return None, "libro_o_fechas_no_acreditados"
        if fx:
            order = record.get("fx_order") or {}
            if (
                order.get("market_key") != "kraken:" + FX[record["quote"]]
                or order.get("side") != "sell"
                or D(order["fx_touch"]) != fx.bid
            ):
                return None, "conversion_no_acreditada"
        elif record["quote"] != "CHF":
            return None, "conversion_no_acreditada"
        if (
            D(facts["slippage"]) != SLIPPAGE
            or D(facts["fee_rate"]) != FEE
            or facts["min_fee_cents"] != MIN_FEE_CENTS
            or probe["units"] <= 0
            or facts["entry_gross_cents"] + facts["entry_fee_cents"] != probe["capital"]
        ):
            return None, "capital_o_costes_no_acreditados"
        gross = int(
            (
                D(100)
                * probe["units"]
                / SCALE
                * native.bid
                * (fx.bid if fx else 1)
                * (1 - SLIPPAGE) ** legs
            ).to_integral_value(rounding=ROUND_FLOOR)
        )
        if not (0 <= record["gross_cents"] <= gross):
            return None, "bruto_incompatible_con_el_bid"
        schedule = facts.get("cost_schedule")
        if schedule is None:
            rate = FEE * legs
            capital = probe["capital"]
        else:
            rates = schedule["per_side_bps"]
            if (
                len(rates) != legs
                or reserved_fee_cents(facts["entry_gross_cents"], rates)
                != facts["reserved_entry_fee_cents"]
            ):
                return None, "reserva_no_acreditada"
            capital = facts["entry_gross_cents"] + facts["reserved_entry_fee_cents"]
            rate = prod(1 + max(FEE, D(str(r)) / 10000) for r in rates) - 1
        if not 0 <= rate < 1:
            return None, "tarifa_fuera_de_dominio"
        # Floors here remain valid for every smaller gross, even when two fee
        # ceilings increase on the same cent and exact net proceeds are nonmonotone.
        upper_net = min(
            gross - legs * MIN_FEE_CENTS,
            int((gross * (1 - rate)).to_integral_value(rounding=ROUND_FLOOR)),
        )
        return bps(upper_net - capital, capital), None
    except ArithmeticError, KeyError, TypeError, ValueError:
        return None, "evidencia_incompleta"


def summarize(block, published, policy, probes):
    if (
        len({r["instrument"] for r in probes}) != len(probes)
        or not probes
        or any(
            r["proposed"] > published
            or r["due"] != r["proposed"] + HORIZON
            or r["due"] + EXIT_GRACE > published
            or not block <= r["proposed"] < block + HORIZON
            for r in probes
        )
    ):
        raise ValueError("Duplicate or immature representative")
    observed, booked, caps = [], [], []
    reasons, no_entry, unknown_entry, cap_failures = (
        Counter(),
        Counter(),
        Counter(),
        Counter(),
    )
    reserved = verified = 0
    for r in probes:
        facts, ex = r["facts"], r["exit"] or {}
        if not r["capital"] or facts.get("bbo_available") is not True:
            if r["pnl"] is not None:
                raise ValueError(
                    "Valued representative lacks an executable entry receipt"
                )
            bucket = no_entry if facts.get("bbo_available") is False else unknown_entry
            bucket[r["reason"] or "sin_prueba_de_entrada"] += 1
            continue
        if r["pnl"] is None or r["exit_at"] is None:
            reason = r["reason"] or "sin_libro_en_plazo"
            reasons[reason] += 1
            if reason == "profundidad_salida":
                value, rejected = bid_ceiling(r)
                if value is None:
                    cap_failures[rejected] += 1
                else:
                    caps.append(value)
            continue
        booked.append(bps(r["pnl"], r["capital"]))
        if ex.get("reserved_pnl_cents") is not None:
            reserved += 1
            verified += int(facts.get("cost_evidence") == COST_EVIDENCE)
            observed.append(bps(ex["reserved_pnl_cents"], ex["reserved_capital_cents"]))
        else:
            observed.append(booked[-1])
    n, m = len(observed), reasons.total()
    count = len(probes)
    qualified = n >= 2 and 3 * n >= 2 * count
    ready = n == verified and verified >= 2 and 3 * verified >= 2 * count
    mean = number(sum(observed) / n) if n else None
    booked_mean = number(sum(booked) / n) if n else None
    checks = {
        "instruments": count,
        "priced": n,
        "qualified": qualified,
        "mean_net_bps": mean,
        "mean_booked_bps": booked_mean,
        "priced_with_fee_reserve": reserved,
        "verified_under_current_costs": verified,
        "block": block,
        "published_at": published,
    }
    for key, actual in checks.items():
        if actual != policy.get(key):
            raise ValueError(f"Published block disagrees on {key}")
    combined = (
        rounded_ceiling((sum(observed) + sum(caps)) / (m + n))
        if m and m == len(caps)
        else None
    )
    return {
        "block_utc": datetime.fromtimestamp(block, UTC).isoformat(),
        "published_utc": datetime.fromtimestamp(published, UTC).isoformat(),
        "instruments": count,
        "priced": n,
        "mean_policy_bps": mean,
        "mean_booked_bps": booked_mean,
        "priced_with_fee_reserve": reserved,
        "verified_current_fees": verified,
        "qualified": qualified,
        "fee_coverage_eligible": ready,
        "overlap": policy["overlap"],
        "positive_independent_evidence": bool(
            ready and not policy["overlap"] and sum(observed) > 0
        ),
        "published_positive_run": policy["positive_run"],
        "published_negative_run": policy["negative_run"],
        "entry_infeasible": dict(no_entry),
        "entry_unknown": dict(unknown_entry),
        "missing_exits": dict(reasons),
        "mean_missing_to_break_even_bps": number(-sum(observed, D(0)) / m)
        if m
        else None,
        "same_instant_upper_bps_for_missing_depth": sorted(
            rounded_ceiling(v) for v in caps
        ),
        "upper_all_executable_entries_mean_bps": combined,
        "why_no_depth_ceiling": dict(cap_failures),
    }


def study(path):
    results = []
    independent_end = 0
    with closing(readonly(path)) as db:
        blocks = db.execute(
            "SELECT block,published,body FROM entry_blocks WHERE published<? ORDER BY block",
            (CUTOFF,),
        )
        for b in blocks:
            at = b["published"]
            # Exit and its failure reason can be written after formation. Do not
            # import a later observation into the policy publication snapshot.
            rows = db.execute(
                """SELECT market,instrument,proposed,due,units,capital,entry,facts,
                CASE WHEN exit_at<=:at THEN exit_at END AS exit_at,
                CASE WHEN exit_at<=:at THEN exit END AS exit,
                CASE WHEN exit_at<=:at THEN pnl END AS pnl,
                CASE WHEN exit_at<=:at OR exit_at IS NULL THEN reason END AS reason
                FROM entry_probes WHERE block=:block AND representative=1 AND proposed<=:at
                ORDER BY proposed,signal""",
                {"at": at, "block": b["block"]},
            )
            probes = []
            for row in rows:
                item = dict(row)
                for key in ("entry", "facts", "exit"):
                    item[key] = json.loads(item[key]) if item[key] else None
                probes.append(item)
            policy = json.loads(b["body"])
            summary = summarize(b["block"], at, policy, probes)
            overlap = min(p["proposed"] for p in probes) < independent_end
            if not overlap:
                independent_end = max(
                    p["exit_at"] if p["exit_at"] is not None else p["due"] + EXIT_GRACE
                    for p in probes
                )
            if (
                policy["overlap"] != overlap
                or policy["last_window_end"] != independent_end
            ):
                raise ValueError(
                    "Published block disagrees on the independent observation window"
                )
            results.append(summary)
    return {
        "cutoff_exclusive_utc": datetime.fromtimestamp(CUTOFF, UTC).isoformat(),
        "protocol_sha256": hashlib.sha256(
            PROTOCOL.read_text("utf-8").encode()
        ).hexdigest(),
        "cost_evidence": COST_EVIDENCE,
        "published_blocks": len(results),
        "representatives": sum(r["instruments"] for r in results),
        "priced": sum(r["priced"] for r in results),
        "blocks": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db", type=Path, default=ROOT / "data/qunbit-v02/universe-strategy.sqlite3"
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = (
        json.dumps(study(args.db), indent=2, allow_nan=False, sort_keys=True) + "\n"
    )
    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        print(report, end="")


if __name__ == "__main__":
    main()
