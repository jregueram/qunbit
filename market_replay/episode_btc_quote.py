"""BTC comparison with prior complete Coinbase minute candles in each fill's own quote currency."""

import argparse
import gzip
import hashlib
import json
import time
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

import requests

from market_replay.episode_btc_reference import CAPTURE, SNAPSHOT, verified_file
from market_replay.episode_btc_trades import matched_stats
from market_replay.episode_fx_attribution import observations
from market_replay.paper_fill_sides import frozen_values_match
from scripts.morning_paper import ro

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "928a883525c9d27d743a700d5f2d96c1371cd57760d16f39945db6d3922ff2f5"
START = int(datetime(2026, 12, 3, tzinfo=UTC).timestamp())
END = START + 19 * 3600
STEP = 4 * 3600
QUOTES = ("EUR", "USD", "USDT")
BASE = "https://api.exchange.coinbase.com/products"
TAPE = ROOT / "docs" / "REFERENCIA_BTC_DIVISA_COINBASE.json.gz"
ARCHIVE_SHA = "7962c87fb06e40f5a0cefd5af65ade82c7d1e26d21f4451065c3fc35253525be"


def windows():
    return [(a, min(a + STEP, END)) for a in range(START, END, STEP)]


def product_url(quote):
    return f"{BASE}/BTC-{quote}"


def candle_url(quote, start, end):
    return product_url(quote) + f"/candles?granularity=60&start={start}&end={end - 1}"


def fetch(session, url):
    for attempt in range(3):
        response = session.get(url, timeout=20, allow_redirects=False)
        if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
            break
        time.sleep(2**attempt)
    if response.status_code not in (200, 404):
        response.raise_for_status()
        raise ValueError("Respuesta HTTP inesperada")
    return {"url": url, "status": response.status_code, "body": response.text}


def product_status(quote, reply):
    if reply["url"] != product_url(quote):
        raise ValueError("Identidad del endpoint de producto inválida")
    obj = json.loads(reply["body"])
    if not isinstance(obj, dict):
        raise TypeError("La ficha del producto no es un objeto")
    if reply["status"] == 404 and isinstance(obj.get("message"), str):
        return "producto_ausente"
    if reply["status"] != 200 or not all(
        k in obj for k in ("id", "base_currency", "quote_currency")
    ):
        raise ValueError("Ficha contemporánea del producto incompleta")
    return (
        "identificado"
        if (obj["id"], obj["base_currency"], obj["quote_currency"])
        == (f"BTC-{quote}", "BTC", quote)
        else "identidad_distinta"
    )


def download():
    result = {"start": START, "end": END, "products": {}}
    with requests.Session() as session:
        session.headers.update({"User-Agent": "Qunbit-paper-research/1.1"})
        for q in QUOTES:
            meta = fetch(session, product_url(q))
            pages = []
            if product_status(q, meta) == "identificado":
                for start, end in windows():
                    pages.append(fetch(session, candle_url(q, start, end)))
            result["products"][q] = {"meta": meta, "pages": pages}
    return result


def page_candles(reply, url, start, end):
    if (reply["url"], reply["status"]) != (url, 200):
        raise ValueError(
            "Respuesta de velas sin el producto, intervalo o estado esperado"
        )
    bars = json.loads(reply["body"], parse_float=str)
    if not isinstance(bars, list) or len(bars) > 300:
        raise ValueError("Formato o longitud de página inválida")
    valid = {}
    previous = None
    for bar in bars:
        if not isinstance(bar, list) or len(bar) != 6:
            raise ValueError("Falta un componente OHLCV")
        t, low, high, op, close, vol = bar
        if type(t) is not int or t % 60 or previous is not None and t >= previous:
            raise ValueError("Tiempos duplicados, desordenados o sin alinear")
        previous = t
        low, high, op, close, vol = map(Fraction, map(str, (low, high, op, close, vol)))
        if not (0 < low <= min(op, close) <= max(op, close) <= high and vol >= 0):
            raise ValueError("Cierre, rango o volumen inválidos")
        # Coinbase can include buckets preceding the request start. Only retain this page's interval.
        if start <= t < end:
            valid[t] = (low, high, op, close, vol)
    return valid


def index(tape):
    if (tape["start"], tape["end"], set(tape["products"])) != (START, END, set(QUOTES)):
        raise ValueError("Día o conjunto de productos inesperado")
    result = {}
    for q in QUOTES:
        record = tape["products"][q]
        status = product_status(q, record["meta"])
        slots = windows() if status == "identificado" else []
        bars = {}
        for (start, end), reply in zip(slots, record["pages"], strict=True):
            bars.update(page_candles(reply, candle_url(q, start, end), start, end))
        result[q] = (status, bars)
    return result


def price_at(series, quote, at, fx):
    start = (at // 60 - 1) * 60
    if fx <= 0:
        raise ValueError("Tipo de conversión no positivo")
    if not START <= start < END:
        return None, "fuera_del_archivo"
    status, bars = series[quote]
    if status != "identificado":
        return None, status
    row = bars.get(start)
    if row is None:
        return None, "falta_minuto_anterior"
    if not row[4]:
        return None, "minuto_sin_volumen"
    return fx * row[3], "cubierto"


def original_fx(snapshot, cohort, wallet):
    selected = {
        f"{f['origen']}/{f['secuencia']}": f for f in snapshot["recibos_normalizados"]
    }
    lookup = {}
    for case in cohort:
        for ref, at, side, qty, mid in case["events"]:
            f = selected[ref]
            row = wallet.execute(
                "SELECT * FROM market_fills WHERE rowid=?", (f["secuencia"],)
            ).fetchone()
            if not row or ref in lookup or f["origen"] != "ampliados":
                raise ValueError("No coincide la identificación del fill")
            r = json.loads(row["receipt"])
            route, n, fx, quote = observations(f, r)
            oid = "M-" + row["request_id"]
            if (
                not frozen_values_match(f, row, row["wallet_asset"], r["book"])
                or (r["id"], r["order_id"], route[0], r["origin"])
                != (oid, oid, row["market_key"], row["origin"])
                or (row["at"], row["side"], row["units"], n.mid * fx.mid)
                != (at, side, qty, Fraction(mid))
            ):
                raise ValueError("El recibo discrepa del extremo congelado")
            lookup[ref] = quote, fx.mid
    return lookup


def benchmark(cohort, lookup, series):
    counts = {q: Counter() for q in QUOTES}
    covered = set()

    def reference(ref, at):
        quote, fx = lookup[ref]
        price, status = price_at(series, quote, at, fx)
        counts[quote][status] += 1
        if price is not None:
            covered.add(ref)
        return price

    result = matched_stats(cohort, reference)
    complete = [c for c in cohort if all(e[0] in covered for e in c["events"])]
    if len(complete) != result["episodios_completos"]:
        raise ValueError("La cobertura por episodio no concilia")
    costs = sum(Fraction(c["move"]) - Fraction(c["net_cents"], 100) for c in complete)
    result["costes_activo_episodios_completos_chf"] = (
        round(float(costs), 6) if complete else None
    )
    result["completos_por_divisa"] = dict(
        Counter(lookup[c["events"][0][0]][0] for c in complete)
    )
    result["extremos_por_divisa"] = counts
    result["mercado_publico"] = {
        q: {
            "estado": status,
            "velas": len(bars),
            "huecos": (END - START) // 60 - len(bars),
            "velas_sin_volumen": sum(v[4] == 0 for v in bars.values()),
        }
        for q, (status, bars) in series.items()
    }
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--collect", action="store_true")
    p.add_argument("--archivo", type=Path, default=TAPE)
    p.add_argument("--data", type=Path, default=ROOT / "data")
    opt = p.parse_args()
    protocol = (
        (ROOT / "docs" / "REFERENCIA_BTC_DIVISA_PROTOCOLO.md")
        .read_bytes()
        .replace(b"\r\n", b"\n")
    )
    if hashlib.sha256(protocol).hexdigest() != PROTOCOL:
        raise ValueError("La especificación ha cambiado")
    if opt.collect:
        tape = download()
        index(tape)
        raw = json.dumps(tape, separators=(",", ":"), ensure_ascii=True).encode()
        with opt.archivo.open("xb") as f:
            f.write(gzip.compress(raw, mtime=0))
        print(hashlib.sha256(opt.archivo.read_bytes()).hexdigest())
    else:
        raw = opt.archivo.read_bytes()
        if hashlib.sha256(raw).hexdigest() != ARCHIVE_SHA:
            raise ValueError("El archivo público difiere del registrado")
        series = index(json.loads(gzip.decompress(raw)))
        snap = verified_file(
            opt.data / "cartera-paridad-20261203-190242.json", SNAPSHOT
        )
        cohort = verified_file(
            opt.data / "btc-referencia-final-episodios-190242.json", CAPTURE
        )["cases"]
        with closing(ro(opt.data / "qunbit-v02" / "paper_v2.sqlite3")) as db:
            db.execute("BEGIN")
            lookup = original_fx(snap, cohort, db)
        print(json.dumps(benchmark(cohort, lookup, series), indent=2))


if __name__ == "__main__":
    main()
