import argparse
from contextlib import closing
from decimal import Decimal as D
import gzip
import json
from pathlib import Path
import sqlite3
import time

from backend.identity import Denied
from paper_trading.market_orders import check_market_lot, depth_legs
from paper_trading.qpu_forward import depth, EXIT_GRACE
from paper_trading.v2_market import SCALE
from paper_trading.v2_sizing import amount, SLIPPAGE

MARKETS = ("kraken:XBTCHF", "mexc:BLESSUSDT")
BASE_CENTS = 10_000


def load_rules(directory, markets=MARKETS):
    with gzip.open(directory / "market-universe.json.gz", "rt", encoding="utf-8") as file:
        catalog = json.load(file)["venues"]
    fields = ("asset_class", "quantity_step", "min_quantity", "min_quote", "catalog_observed_at")
    rows = {key: row for venue in catalog.values() for key, row in venue.items()}
    keys = rows if markets is None else (*markets, "kraken:USDTCHF")
    return {key: {field: rows[key].get(field) for field in (*fields, "quote")} for key in keys}


def leg(evidence, rules, side, units):
    key = evidence["market_key"]
    fx = evidence["fx_book"]
    quote = evidence["quote"]
    row = dict(rules[key], market_key=key, quote=quote,
               native_depth=evidence["native_book"], fx_depth=fx,
               fx_rules=rules.get("kraken:" + quote + "CHF") if fx else None)
    conversion = check_market_lot(row, side, units)
    touch = "ask" if side == "buy" else "bid"
    if any(quantity > D(book[touch + "_size"])
           for _, book, quantity in depth_legs(row, side, units, conversion)):
        raise ValueError("profundidad insuficiente")
    _, gross, fee = amount(depth(evidence["book"]), side, units, legs=2 if fx else 1,
                           settled_chf=D(conversion["settlement_chf"]) if conversion else None)
    return gross, fee


def score(entry, exit_book, rules, target):
    key = entry["market_key"]
    if not all(rules[key].get(field) for field in ("quantity_step", "min_quantity", "min_quote")):
        return {"reason": "faltan lotes o mínimos documentados"}
    step = D(rules[key]["quantity_step"])
    ask = D(entry["book"]["ask"])
    legs = 2 if entry["fx_book"] else 1
    units = int(int(D(target) / (ask * (1 + SLIPPAGE)**legs * step)) * step * SCALE)
    try:
        if units <= 0:
            raise ValueError("cantidad redondeada a cero")
        gross, fee = leg(entry, rules, "buy", units)
        proceeds, exit_fee = leg(exit_book, rules, "sell", units)
        if gross + fee > BASE_CENTS or proceeds <= exit_fee:
            raise ValueError("capital o importe de salida insuficiente")
    except (Denied, ValueError) as error:
        return {"reason": error.reason if isinstance(error, Denied) else str(error)}
    return {"quantity_units": units, "gross_cents": gross, "fees_cents": fee + exit_fee,
            "pnl_cents": proceeds - exit_fee - gross - fee}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    parser.add_argument("--study", type=Path, required=True)
    args = parser.parse_args()
    protocol = json.loads(args.study.read_text(encoding="utf-8-sig"))
    starts = protocol.get("market_starts", dict.fromkeys(MARKETS, protocol["start"]))
    now = time.time()
    with closing(sqlite3.connect((args.data / "universe-strategy.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        probes = db.execute("""SELECT signal, market, proposed, due, entry, exit, exit_at, reason, pnl
            FROM entry_probes WHERE proposed >= ? ORDER BY proposed,signal""",
            (min(starts.values()),)).fetchall()
    results = []
    for signal, market, proposed, due, entry, exit_book, exit_at, reason, pnl in probes:
        if market not in starts or proposed < starts[market]:
            continue
        result = dict(signal=signal, market=market, proposed=proposed, due=due, exit_at=exit_at)
        if not exit_book or exit_at is None or not due <= exit_at <= due + EXIT_GRACE:
            result["status"] = reason or ("pending" if now <= due + EXIT_GRACE else "missing_paired_exit")
        elif pnl is None and reason not in ("profundidad_salida", "minimo_salida", "importe_insuficiente_salida"):
            result["status"] = reason or "missing_engine_result"
        else:
            entered, closed = json.loads(entry), json.loads(exit_book)
            if closed["first_received"] < due:
                result["status"] = "exit_book_precedes_horizon"
            else:
                result.update(status="observed" if pnl is not None else "engine_exit_blocked",
                              engine_pnl_cents=pnl, engine_reason=reason, sizes={
                    str(size): score(entered, closed, protocol["rules"], size) for size in (10, 20)})
        results.append(result)
    totals = {}
    for size in ("10", "20"):
        pairs = [(r["engine_pnl_cents"], r["sizes"][size]["pnl_cents"]) for r in results
                 if r.get("engine_pnl_cents") is not None
                 and "pnl_cents" in r.get("sizes", {}).get(size, {})]
        unpaired = sum(r["status"] == "engine_exit_blocked"
                       and "pnl_cents" in r.get("sizes", {}).get(size, {}) for r in results)
        totals[size] = dict(paired=len(pairs), executable_when_engine_blocked=unpaired,
                            engine_pnl_cents=sum(p[0] for p in pairs) if pairs else None,
                            shadow_pnl_cents=sum(p[1] for p in pairs) if pairs else None,
                            shadow_pct_of_100_chf=sum(p[1] for p in pairs) / 100 if pairs else None)
    output = args.study.with_name("shadow-100chf-results.json")
    common = [r for r in results if r.get("engine_pnl_cents") is not None
              and all("pnl_cents" in r.get("sizes", {}).get(size, {})
                                      for size in ("10", "20"))]
    same_signals = {
        "paired": len(common),
        "engine_pnl_cents": sum(r["engine_pnl_cents"] for r in common) if common else None,
        "10_pnl_cents": sum(r["sizes"]["10"]["pnl_cents"] for r in common) if common else None,
        "20_pnl_cents": sum(r["sizes"]["20"]["pnl_cents"] for r in common) if common else None,
    }
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps(dict(as_of=now, base_chf=100, totals=totals,
                                         same_signals=same_signals, market_starts=starts, signals=results),
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(output)


if __name__ == "__main__":
    main()
