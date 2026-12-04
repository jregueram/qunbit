"""Inspect time provenance of the saved spot catalogue, without scoring or fetching any market."""

import argparse
import gzip
import hashlib
import json
import math
from pathlib import Path

VENUES = ("kraken", "gate", "mexc")


def valid_time(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def inventory(data):
    if data.get("schema") != 1:
        raise ValueError("Esquema de catálogo desconocido")
    counts = {}
    for venue in VENUES:
        rows = data["venues"].get(venue, {})
        source = data["sources"].get(venue, {})
        bbo = pair_times = batch_times = 0
        different_dates = set()
        for key, row in rows.items():
            if row["venue"] != venue or row["market_key"] != key:
                raise ValueError("Identidad de instrumento inconsistente")
            bid, ask = row.get("bid"), row.get("ask")
            bbo += valid_time(bid) and valid_time(ask) and bid <= ask
            pair_times += valid_time(row.get("bid_at")) and valid_time(row.get("ask_at"))
            if valid_time(row.get("source_at")):
                different_dates.add(row["source_at"])
            batch_times += (valid_time(row.get("source_at")) and valid_time(row.get("received_at"))
                            and row["source_at"] == source.get("source_at")
                            and row["received_at"] == source.get("received_at"))
        counts[venue] = dict(pares=len(rows), mejores_puntas_ordenadas=bbo,
                             con_campos_bid_at_y_ask_at=pair_times,
                             con_las_fechas_del_lote=batch_times,
                             sellos_source_at_distintos=len(different_dates))
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=Path("data/qunbit-v02/market-universe.json.gz"))
    args = parser.parse_args()
    blob = args.catalog.read_bytes()
    data = json.loads(gzip.decompress(blob))
    result = {"sha256": hashlib.sha256(blob).hexdigest(), "plazas_spot": inventory(data)}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
