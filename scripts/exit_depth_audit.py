"""Read-only, two-cutoff FIFO audit of the depth recorded on expanded-market entries."""

import argparse
from collections import Counter, defaultdict, deque
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import sqlite3
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
SCALE = 100_000_000
CUTOFF = "2026-12-03T06:26:48+00:00"
FOLLOWUP = "2026-12-03T06:33:00+00:00"


def epoch(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("Se requiere fecha y zona horaria")
    return value.timestamp()


def events(db, end):
    items = []
    for row in db.execute("SELECT id,asset,units,value_cents,at FROM funding WHERE asset<>'CHF'"):
        at = epoch(row["at"])
        if at <= end:
            items.append(dict(at=at, seq=row["id"], source="contribution", asset=row["asset"],
                              side="buy", units=row["units"], gross=row["value_cents"], fee=0))
    for row in db.execute("SELECT id AS seq,at,asset,side,units,gross,fee FROM fills WHERE at<=?", (end,)):
        items.append({**dict(row), "source": "core"})
    for row in db.execute("""SELECT rowid AS seq,at,wallet_asset AS asset,side,units,
                             gross,fee,receipt,origin,market_key FROM market_fills WHERE at<=?""", (end,)):
        items.append({**dict(row), "source": "market"})
    items.sort(key=lambda i: (i["at"], i["source"], i["seq"]))
    last_sources = {}
    for item in items:
        key = (item["at"], item["asset"])
        if key in last_sources and last_sources[key] != item["source"]:
            raise ValueError("Orden relativo entre dos diarios ambiguo para el mismo saldo")
        last_sources[key] = item["source"]
    return items


@dataclass
class Match:
    units: int = 0
    cost: Fraction = Fraction()
    proceeds: Fraction = Fraction()
    sell_count: int = 0


@dataclass
class Lot:
    units: int
    cost: int
    gross: int
    key: str
    alone: str
    position: str
    native_alone: str
    native_position: str
    remaining: int = field(init=False)
    matches: dict = field(default_factory=lambda: {"by_cut": Match(), "after_cut": Match()})

    def __post_init__(self):
        self.remaining = self.units


def classify(book, units, held):
    if not isinstance(book, dict) or book.get("bid_size") is None:
        return "unknown", "unknown"
    size = Decimal(str(book["bid_size"]))
    if not size.is_finite() or size < 0:
        raise ValueError("Profundidad inválida en el recibo")
    return tuple("exceeded" if n > size * SCALE else "within" for n in (units, held + units))


def chf(cents):
    return round(float(cents) / 100, 4)


def group(entries, window):
    firms = set()
    cost = proceeds = Fraction()
    partial = matched_lots = losing = 0
    returns = []
    for lot in entries:
        match = lot.matches[window]
        if match.units:
            firms.add(lot.key)
            matched_lots += 1
            partial += match.units < lot.units
            delta = match.proceeds - match.cost
            cost += match.cost
            proceeds += match.proceeds
            losing += delta < 0
            returns.append(float(10000 * delta / match.cost))
    initial = sum(l.cost for l in entries)
    closed_before = sum(l.matches["by_cut"].cost for l in entries) if window == "after_cut" else 0
    return dict(lots=len(entries), markets=len({l.key for l in entries}), matched_lots=matched_lots,
                partially_matched_in_window=partial, matched_markets=len(firms), losing_matched_lots=losing,
                original_gross_chf=chf(sum(l.gross for l in entries)), original_basis_chf=chf(initial),
                open_basis_at_window_end_chf=chf(initial - closed_before - cost),
                basis_matched_chf=chf(cost), proceeds_net_chf=chf(proceeds),
                realized_net_chf=chf(proceeds-cost),
                matched_basis_pct=round(float(100 * cost / initial), 4) if initial else None,
                weighted_net_bps=round(float(10000 * (proceeds-cost) / cost), 4) if cost else None,
                median_lot_net_bps=round(median(returns), 4) if returns else None)


def audit(items, cut, end):
    if end < cut:
        raise ValueError("Seguimiento anterior al corte")
    held, pools, selected = Counter(), defaultdict(deque), []
    sale_events, selected_sale_events = Counter(), Counter()
    for row in items:
        if row["at"] > end:
            continue
        a = row["asset"]
        n = row["units"]
        if n <= 0 or row["gross"] <= 0 or row["fee"] < 0:
            raise ValueError("Evento histórico con cantidad o importe no válido")
        if row["side"] == "buy":
            selected_buy = (row["at"] <= cut and row["source"] == "market" and row["origin"] == "automatic")
            receipt = json.loads(row["receipt"]) if selected_buy else {}
            alone, position = classify(receipt.get("book"), n, held[a])
            native_alone, native_position = classify(receipt.get("native_book"), n, held[a])
            lot = Lot(n, row["gross"] + row["fee"], row["gross"], row.get("market_key", a),
                      alone, position, native_alone, native_position)
            if selected_buy:
                selected.append(lot)
            pools[a].append((lot, selected_buy))
            held[a] += n
            continue
        if row["side"] != "sell" or n > held[a]:
            raise ValueError("Inventario de apertura incompleto: FIFO indeterminado")
        held[a] -= n
        remaining = n
        window = "by_cut" if row["at"] <= cut else "after_cut"
        sale_events[window] += 1
        used = False
        while remaining:
            lot, selected_buy = pools[a][0]
            consumed = min(lot.remaining, remaining)
            if selected_buy:
                used = True
                match = lot.matches[window]
                match.units += consumed
                match.cost += Fraction(lot.cost * consumed, lot.units)
                match.proceeds += Fraction((row["gross"] - row["fee"]) * consumed, n)
                match.sell_count += 1
            lot.remaining -= consumed
            remaining -= consumed
            if not lot.remaining:
                pools[a].popleft()
        selected_sale_events[window] += used
    result = {}
    for label in ("alone", "position", "native_alone", "native_position"):
        result[label] = {bucket: {window: group(entries, window) for window in ("by_cut", "after_cut")}
                         for bucket in ("within", "exceeded", "unknown")
                         if (entries := [l for l in selected if getattr(l, label) == bucket])}
    return dict(automatic_buys=len(selected), sale_events=dict(sale_events),
                sales_matched_to_sample=dict(selected_sale_events), classifications=result)


def read(db_path, cut, end):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        items = events(db, end)
        return audit(items, cut, end)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=ROOT / "data/qunbit-v02/paper_v2.sqlite3")
    cli.add_argument("--cut", default=CUTOFF)
    cli.add_argument("--through", default=FOLLOWUP)
    cli.add_argument("--private-report", action="store_true", help="Guardar los importes sólo en data/")
    args = cli.parse_args()
    result = read(args.db, epoch(args.cut), epoch(args.through))
    if args.private_report:
        payload = dict(cut=args.cut, through=args.through, **result)
        target = ROOT / "data/exit-depth-private-audit.json"
        target.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print("Cohorte", result["automatic_buys"], "compras. Ventas con emparejamiento",
          result["sales_matched_to_sample"])
