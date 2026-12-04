"""Reconcile prespecified historical buy requests with the first public Kraken prints."""

import argparse
import gzip
import hashlib
import json
import time
from datetime import UTC, datetime
from decimal import Decimal as D
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from market_replay import candle_capacity as ref
from market_replay import entry_fee_quarters as quarters
from market_replay import kraken_quarter_inputs as src
from paper_trading.v2_market import SCALE, stamp

URL = "https://api.kraken.com/0/public/Trades"
PAIRS = {"BTC": "XXBTZUSD", "ETH": "XETHZUSD", "SOL": "SOLUSD", "XRP": "XXRPZUSD",
         "DOGE": "XDGUSD", "ADA": "ADAUSD"}
DOCS = src.ROOT / "docs"
ARCHIVE = DOCS / "CINTA_APERTURAS_ENTRADA.json.gz"
REPORT = DOCS / "CINTA_APERTURAS.json"
PROTOCOL = DOCS / "CINTA_APERTURAS_PROTOCOLO.md"
POLICY = D(".005")


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(content):
    return hashlib.sha256(content).hexdigest()


def demands():
    frozen = src.ARCHIVE.read_bytes()
    if sha(frozen) != ref.ARCHIVE_HASH:
        raise ValueError("La fuente de desarrollo cambió.")
    windows = json.loads(gzip.decompress(frozen))["windows"]
    published = json.loads(ref.OUTPUT.read_bytes())["weeks"]
    weeks = {}
    for start in src.STARTS:
        times, rows, _ = quarters.align(windows[str(start)], start)
        result, trace = quarters.run_rule(times, rows, True, ref.harness.SCENARIOS["paper_10bp"],
                                         return_tape=True, fill_participation=POLICY)
        previous = published[stamp(start)]["scenarios"]["paper_10bp"]["realized_volume_cap"]["reserved"]
        if result["fill_trace_sha256"] != previous["fill_trace_sha256"]:
            raise ValueError("La trayectoria difiere de CAPACIDAD_VELAS.")
        buys = sorted((t, a, str(q)) for t, a, side, _, q in trace["decisions"]
                      if side == "buy" and q is not None and D(q) > 0)
        fills = {(t, a): q for _, a, side, q, _, _, t in trace["fills"] if side == "buy"}
        items = []
        for t, a, q in buys[:4]:
            i = (int(t) - times[0]) // src.INTERVAL
            bar = rows[a][i] if i < len(times) else None
            items.append({"pair": PAIRS[a], "start": int(t), "requested": q,
                          "prior_close": rows[a][i-1][4],
                          "prior_fill": str(D(fills.get((t, a), 0)) / SCALE),
                          "bar": ([*bar[1:5], bar[6], bar[7]] if bar is not None else None)})
        weeks[stamp(start)] = {"total_requests": len(buys), "selected": items,
                               "original_fill_sha256": result["fill_trace_sha256"]}
    return weeks


def get_page(pair, cursor):
    url = URL + "?" + urlencode({"pair": pair, "since": cursor, "count": 1000})
    with urlopen(Request(url, headers={"User-Agent": "Qunbit-paper-research/1.1"}), timeout=12) as res:
        raw = res.read(512_001)
    if len(raw) > 512_000:
        raise ValueError("Respuesta superior al límite.")
    data = json.loads(raw, parse_float=str)
    if data["error"] or set(data["result"]) != {pair, "last"}:
        raise ValueError("Respuesta de mercado no identificada.")
    return data["result"][pair], int(data["result"]["last"]), sha(raw)


def capture_window(item, get=get_page, pause=time.sleep):
    start = item["start"]
    cursor = (start - 1) * 10**9
    kept, pages, previous = [], [], None
    for _ in range(2):
        rows, after, digest = get(item["pair"], cursor)
        if not rows or len(rows) > 1000 or after <= cursor:
            raise ValueError("Página incompleta o cursor sin avance.")
        pages.append({"since": str(cursor), "last": str(after), "rows": len(rows), "sha256": digest})
        for index, raw in enumerate(rows):
            price, size, when, side, kind, _, ident = raw
            row = [str(when), str(price), str(size), side, kind, ident]
            t = D(row[0])
            if (t < start - 1 or min(D(price), D(size)) <= 0 or side not in ("b", "s")
                    or type(ident) is not int or ident <= 0):
                raise ValueError("Cruce inválido.")
            if previous is not None:
                if index == 0 and len(pages) > 1 and row == previous:
                    continue
                if t < D(previous[0]) or ident <= previous[-1]:
                    raise ValueError("Cinta desordenada o identidad repetida.")
            previous = row
            if t >= start + src.INTERVAL:
                return {"pages": pages, "trades": kept, "first_after": row}
            if t >= start:
                kept.append(row)
        cursor = after
        if len(pages) < 2:
            pause(1.05)
    raise ValueError("Dos páginas sin testigo posterior.")


def metrics(item, capture):
    if item["bar"] is None:
        raise ValueError("Intervalo fuera de la semana de desarrollo.")
    trades = capture["trades"]
    start = item["start"]
    witness = capture["first_after"]
    if D(witness[0]) < start + src.INTERVAL:
        raise ValueError("Falta testigo posterior al intervalo.")
    previous = None
    for row in [*trades, witness]:
        if (len(row) != 6 or min(D(row[1]), D(row[2])) <= 0 or row[3] not in ("b", "s")
                or type(row[5]) is not int or row[5] <= 0 or (previous is not None
                and (row[5] <= previous[5] or D(row[0]) < D(previous[0])))):
            raise ValueError("Cinta duplicada, desordenada o inválida.")
        previous = row
    op, hi, lo, close, vol = map(D, item["bar"][:5])
    n = item["bar"][5]
    px = [D(t[1]) for t in trades]
    volume = sum((D(t[2]) for t in trades), D(0))
    if (len(trades) != n or any(not start <= D(t[0]) < start + src.INTERVAL for t in trades)
            or (n > 0 and [px[0], max(px), min(px), px[-1]] != [op, hi, lo, close])
            or abs(volume - vol) > D("1e-8") * n):
        raise ValueError("Precio, volumen o número de cruces inconciliables con la vela.")
    minute = [t for t in trades if D(t[0]) < start + 60 and D(t[1]) <= op]
    minute_vol = sum((D(t[2]) for t in minute), D(0))
    aggressive = sum((D(t[2]) for t in minute if t[3] == "b"), D(0))
    first = D(trades[0][2]) if trades else D(0)
    q = D(item["requested"])

    def supported(v, part):
        return str(min(q, D(int(v * part * SCALE)) / SCALE))

    return {"actual_bar_volume": str(volume), "first_units": str(first),
            "first_delay_s": str(D(trades[0][0]) - start) if trades else None,
            "first_side": trades[0][3] if trades else None, "minute_units_at_or_below_open": str(minute_vol),
            "minute_buy_aggressor_units_at_or_below_open": str(aggressive),
            "supported_qty": {"bar": supported(vol, POLICY), "first": supported(first, POLICY),
                              "minute": supported(minute_vol, POLICY), "first_all": supported(first, D(1))}}


def capture():
    weeks = demands()
    tape = {}
    for week in weeks.values():
        for item in week["selected"]:
            key = f"{item['pair']}/{item['start']}"
            if item["bar"] is None:
                continue
            try:
                tape[key] = capture_window(item)
            except (OSError, ValueError, KeyError) as err:
                tape[key] = {"error": str(err)}
            time.sleep(1.05)
    return {"weeks": weeks, "tape": tape, "retrieved_utc": datetime.now(UTC).isoformat(),
            "source": URL, "candle_archive_sha256": ref.ARCHIVE_HASH}


def study(blob):
    if blob["source"] != URL or blob["candle_archive_sha256"] != ref.ARCHIVE_HASH:
        raise ValueError("Origen distinto al prerregistrado.")
    rows = []
    totals = dict.fromkeys(("demand", "covered_demand", "old_fill", "old_fill_covered",
                            "bar", "first", "minute", "first_all"), D(0))
    for week, group in blob["weeks"].items():
        for item in group["selected"]:
            price, q = map(D, (item["prior_close"], item["requested"]))
            totals["demand"] += price * q
            old = D(item["prior_fill"])
            totals["old_fill"] += price * old
            record = {**item, "week": week}
            tape = blob["tape"].get(f"{item['pair']}/{item['start']}", {})
            try:
                if "error" in tape:
                    raise ValueError(tape["error"])
                record["ticks"] = metrics(item, tape)
            except (ValueError, KeyError) as err:
                record["uncovered_reason"] = str(err)
            else:
                totals["covered_demand"] += price * q
                totals["old_fill_covered"] += price * old
                for k, v in record["ticks"]["supported_qty"].items():
                    totals[k] += price * D(v)
            rows.append(record)
    assessed = [r for r in rows if "ticks" in r]
    exceeded = sum(D(r["prior_fill"]) > D(r["ticks"]["supported_qty"]["first"]) for r in assessed)
    known = totals["covered_demand"]
    return {"protocol_sha256": sha(PROTOCOL.read_text("utf-8").encode()),
            "data_sha256": sha(canonical(blob)), "source": URL,
            "weekly_requests": {w: g["total_requests"] for w, g in blob["weeks"].items()},
            "selected": len(rows), "reconciled": len(assessed), "old_fills_exceed_first_cap": exceeded,
            "requests_above_whole_first_print": sum(D(r["requested"]) > D(r["ticks"]["first_units"])
                                                     for r in assessed),
            "usd_at_prior_close": {k: round(float(v), 4) for k, v in totals.items()},
            "uncovered_demand_usd": round(float(totals["demand"] - known), 4),
            "covered_demand_pct": {k: round(float(100 * totals[k] / known), 4) if known else None
                                   for k in ("bar", "first", "minute", "first_all", "old_fill_covered")},
            "hypothesis_supported_in_reconciled_sample": bool(known and totals["first"] < totals["bar"] and exceeded),
            "orders": rows}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--capture", action="store_true")
    cli.add_argument("--verify", action="store_true")
    args = cli.parse_args()
    if args.capture:
        if ARCHIVE.exists():
            cli.error("La captura ya existe.")
        blob = capture()
        with ARCHIVE.open("xb") as f:
            f.write(gzip.compress(canonical(blob), mtime=0))
    else:
        blob = json.loads(gzip.decompress(ARCHIVE.read_bytes()))
    report = study(blob)
    if args.verify:
        if demands() != blob["weeks"] or report != json.loads(REPORT.read_bytes()):
            raise ValueError("La demanda o el recibo difieren.")
        print("Demanda y cinta reproducidas.")
    elif args.capture:
        with REPORT.open("x", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.write("\n")
    else:
        print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
