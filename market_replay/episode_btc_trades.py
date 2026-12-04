"""Ex-post BTC/CHF last-sale reference under the preregistered 60- and 300-second limits."""

import argparse
import gzip
import hashlib
import json
import time
from bisect import bisect_left
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from market_replay.episode_btc_reference import CAPTURE, matched_interval, verified_file
from paper_trading.v2_market import SCALE

URL = "https://api.kraken.com/0/public/Trades"
START = 1_796_256_000
END = START + 18 * 3600 + 300
PAIR = "XBTCHF"
TRADE_SHA256 = "3d5d83a5c6caa615eb51e44d2f5ff4ae72fd0cf4aa62ab42ce0c52db39831691"


def fetch_page(since):
    endpoint = URL + "?" + urlencode({"pair": PAIR, "since": str(since), "count": 1000})
    req = Request(endpoint, headers={"User-Agent": "Qunbit-paper-research/1.1"})
    with urlopen(req, timeout=20) as response:
        raw = response.read()
    payload = json.loads(raw, parse_float=Decimal)
    if payload.get("error"):
        raise ValueError(f"Kraken rechazó la consulta: {payload['error']}")
    result = payload["result"]
    if set(result) != {PAIR, "last"}:
        raise ValueError("Identidad del mercado distinta de XBTCHF")
    return result[PAIR], int(result["last"]), hashlib.sha256(raw).hexdigest()


def download(start=START, end=END, fetch=fetch_page, delay=1.1):
    cursor = start * 10**9
    kept, pages, previous, sentinel = [], [], None, None
    while sentinel is None:
        rows, after, digest = fetch(cursor)
        if not rows or len(rows) > 1000 or after <= cursor:
            raise ValueError("Página vacía o cursor sin avance antes del corte")
        for price, size, when, side, order, misc, ident in rows:
            normalized = [
                int(ident),
                str(when),
                str(price),
                str(size),
                side,
                order,
                misc,
            ]
            at = Fraction(str(when))
            if (
                at < start
                or Fraction(str(price)) <= 0
                or Fraction(str(size)) <= 0
                or int(ident) != ident
            ):
                raise ValueError("Fecha, identidad, precio o volumen inválidos")
            if previous is not None:
                if normalized == previous:
                    continue
                if ident != previous[0] + 1 or at < Fraction(previous[1]):
                    raise ValueError("Hueco, desorden o conflicto entre negocios")
            previous = normalized
            if at < end:
                kept.append(normalized)
            elif sentinel is None:
                sentinel = normalized
        pages.append(
            {
                "since": str(cursor),
                "last": str(after),
                "rows": len(rows),
                "first_id": rows[0][-1],
                "last_id": rows[-1][-1],
                "response_sha256": digest,
            }
        )
        cursor = after
        if sentinel is None:
            time.sleep(delay)
    return {
        "source": URL,
        "pair": PAIR,
        "from_utc": start,
        "until_exclusive_utc": end,
        "retrieved_utc": datetime.now(UTC).isoformat(),
        "pages": pages,
        "trades": kept,
        "first_after_cut": sentinel,
    }


def validate(tape):
    if (
        tape["source"] != URL
        or tape["pair"] != PAIR
        or (tape["from_utc"], tape["until_exclusive_utc"]) != (START, END)
    ):
        raise ValueError("Cinta de otro mercado o intervalo")
    last_id, last_time = None, None
    for r in [*tape["trades"], tape["first_after_cut"]]:
        ident, at, price, qty = (
            int(r[0]),
            Fraction(r[1]),
            Fraction(r[2]),
            Fraction(r[3]),
        )
        if (
            min(price, qty) <= 0
            or at < START
            or (last_id is not None and (ident != last_id + 1 or at < last_time))
        ):
            raise ValueError("Cinta incompleta o registros inválidos")
        last_id, last_time = ident, at
    if not tape["trades"] or Fraction(tape["trades"][-1][1]) >= END or last_time < END:
        raise ValueError("Falta acreditar el límite temporal de la cinta")
    if not tape["pages"]:
        raise ValueError("Falta la trazabilidad de las páginas")
    cursor, prior_id = START * 10**9, None
    for p in tape["pages"]:
        if (
            int(p["since"]) != cursor
            or int(p["last"]) <= cursor
            or not 1 <= p["rows"] <= 1000
            or prior_id is not None
            and p["first_id"] not in (prior_id, prior_id + 1)
        ):
            raise ValueError("La paginación no concilia con los identificadores")
        prior_id, cursor = p["last_id"], int(p["last"])
    if (
        tape["pages"][0]["first_id"] != tape["trades"][0][0]
        or not tape["pages"][-1]["first_id"] <= last_id <= prior_id
    ):
        raise ValueError("Los extremos del archivo no coinciden con la paginación")


class PriorTrades:
    def __init__(self, rows):
        self.trades = rows
        self.times = [Fraction(r[1]) for r in rows]

    def at(self, target, age):
        i = bisect_left(self.times, target) - 1
        if i < 0 or target - self.times[i] > age:
            return None
        return Fraction(self.trades[i][2])


def stats(cases, quotes, age):
    return {
        "edad_max_s": age,
        **matched_stats(cases, lambda ref, at: quotes.at(at, age)),
    }


def matched_stats(cases, reference_price):
    all_intervals, complete = Counter(), Counter()
    covered = Counter()
    for case in cases:
        held, last, totals, eligible = 0, None, Counter(), True
        for ref, when, side, units, price in case["events"]:
            at, mid = Fraction(str(when)), Fraction(price)
            btc = reference_price(ref, at)
            covered["recibos"] += 1
            covered["recibos_con_negocio"] += btc is not None
            if last:
                prev_at, prev_mid, prev_btc = last
                if at < prev_at or (at == prev_at and prev_mid != mid):
                    raise ValueError("Secuencia temporal ambigua")
                exposure_seconds = Fraction(held, SCALE) * prev_mid * (at - prev_at)
                covered["intervalos"] += 1
                covered["exposicion_tiempo"] += exposure_seconds
                totals["movimiento_completo"] += Fraction(held, SCALE) * (
                    mid - prev_mid
                )
                if btc is not None and prev_btc is not None:
                    instrument, benchmark = matched_interval(
                        held, prev_mid, mid, prev_btc, btc
                    )
                    for target in (all_intervals, totals):
                        target.update(
                            {
                                "intervalos": 1,
                                "activo": instrument,
                                "btc": benchmark,
                                "exposicion_tiempo": exposure_seconds,
                            }
                        )
                else:
                    eligible = False
            if units <= 0 or side not in ("buy", "sell"):
                raise ValueError("Movimiento de inventario inválido")
            held += units if side == "buy" else -units
            if held < 0:
                raise ValueError("Venta anterior a su inventario")
            last = at, mid, btc
        if held != 0 or totals["movimiento_completo"] != Fraction(case["move"]):
            raise ValueError("El saldo o el movimiento no concilia con el expediente")
        if eligible:
            complete.update(totals)
            covered["episodios_completos"] += 1
            covered["completos_pierden_bruto"] += totals["activo"] < 0
            covered["completos_por_debajo_btc"] += totals["activo"] < totals["btc"]
            covered["neto_incluido_centimos"] += case["net_cents"]
        else:
            covered["neto_excluido_centimos"] += case["net_cents"]

    def summarize(c):
        if not c["intervalos"]:
            return None
        return {
            "intervalos": c["intervalos"],
            "activo_chf": round(float(c["activo"]), 6),
            "btc_chf": round(float(c["btc"]), 6),
            "efectivo_chf": 0,
            "activo_menos_btc_chf": round(float(c["activo"] - c["btc"]), 6),
            "exposicion_chf_segundos": round(float(c["exposicion_tiempo"]), 6),
        }

    return {
        "episodios": len(cases),
        "recibos": covered["recibos"],
        "recibos_con_negocio": covered["recibos_con_negocio"],
        "intervalos": covered["intervalos"],
        "intervalos_con_dos_negocios": all_intervals["intervalos"],
        "episodios_completos": covered["episodios_completos"],
        "completos_con_caida_del_activo": covered["completos_pierden_bruto"],
        "completos_por_debajo_de_btc": covered["completos_por_debajo_btc"],
        "neto_paper_incluido_centimos": covered["neto_incluido_centimos"],
        "neto_paper_excluido_centimos": covered["neto_excluido_centimos"],
        "exposicion_total_chf_segundos": round(float(covered["exposicion_tiempo"]), 6),
        "primario_episodios_completos": summarize(complete),
        "subtotal_intervalos_cubiertos": summarize(all_intervals),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--download", type=Path)
    group.add_argument("--tape", type=Path)
    parser.add_argument("--episodes", type=Path)
    args = parser.parse_args()
    if args.download:
        tape = download()
        validate(tape)
        raw = json.dumps(
            tape, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode()
        with args.download.open("xb") as file:
            file.write(gzip.compress(raw, mtime=0))
        print(
            len(tape["trades"]), hashlib.sha256(args.download.read_bytes()).hexdigest()
        )
    else:
        if not args.episodes:
            parser.error("--tape requiere --episodes")
        tape = json.loads(gzip.decompress(args.tape.read_bytes()))
        validate(tape)
        canonical = json.dumps(
            tape["trades"], separators=(",", ":"), ensure_ascii=True
        ).encode()
        if hashlib.sha256(canonical).hexdigest() != TRADE_SHA256:
            raise ValueError("Los negocios no coinciden con la cinta congelada")
        cases = verified_file(args.episodes, CAPTURE)["cases"]
        q = PriorTrades(tape["trades"])
        print(json.dumps([stats(cases, q, age) for age in (60, 300)], indent=2))


if __name__ == "__main__":
    main()
