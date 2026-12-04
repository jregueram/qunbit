"""Reproduce the four development weeks with capacity at the opening trade only."""

import argparse
import gzip
import hashlib
import json
import time
from decimal import Decimal
from pathlib import Path

from market_replay import candle_capacity as ref
from market_replay import entry_fee_quarters as quarters
from market_replay import kraken_quarter_inputs as src
from market_replay import opening_prints as tape
from paper_trading.v2_market import SCALE, stamp

TITLE = "CARTERA_PRIMER_CRUCE"
ARCHIVE = tape.DOCS / (TITLE + "_ENTRADA.json.gz")
REPORT = tape.DOCS / (TITLE + ".json")
PROTOCOL = tape.DOCS / (TITLE + "_PROTOCOLO.md")


def first_quantity(record, pair, bar):
    start = bar[0]
    if record["pair"] != pair or record["since"] != (start - 1) * 10**9:
        raise ValueError("Mercado o inicio de consulta incorrecto")
    ticks = record["prefix"]
    if not ticks or len(ticks) > 1000:
        raise ValueError("Falta el testigo de la apertura")
    prev_id, prev_time = None, Decimal(start - 1)
    for i, (at, price, units, ident) in enumerate(ticks):
        when, px, qty = map(Decimal, (at, price, units))
        if (
            min(px, qty) <= 0
            or not prev_time <= when < start + src.INTERVAL
            or type(ident) is not int
            or ident <= 0
            or (prev_id is not None and ident != prev_id + 1)
            or (when >= start) != (i == len(ticks) - 1)
        ):
            raise ValueError("La cinta no acredita el primer cruce")
        prev_id, prev_time = ident, when
    if bar[7] <= 0 or px != Decimal(bar[1]) or qty > Decimal(bar[6]) + Decimal("1e-8"):
        raise ValueError("El primer cruce difiere de la vela de Kraken")
    return qty


def load_opening(pair, bar):
    since = (bar[0] - 1) * 10**9
    trades, _, digest = tape.get_page(pair, since)
    prefix = []
    for price, qty, at, _, _, _, ident in trades:
        prefix.append([str(at), str(price), str(qty), ident])
        if Decimal(str(at)) >= bar[0]:
            break
    record = {"pair": pair, "since": since, "response_sha256": digest, "prefix": prefix}
    first_quantity(record, pair, bar)
    return record


class FirstPrints:
    def __init__(self, records, cache=None):
        self.records = records
        self.cache = cache

    def __call__(self, asset, bar):
        pair = tape.PAIRS[asset]
        key = f"{pair}-{bar[0]}"
        if key not in self.records:
            if self.cache is None:
                raise ValueError("Falta una apertura en la captura congelada")
            path = self.cache / (key + ".json")
            if path.exists():
                record = json.loads(path.read_bytes())
            else:
                record = load_opening(pair, bar)
                temp = path.with_suffix(".tmp")
                temp.write_bytes(tape.canonical(record))
                temp.replace(path)
                time.sleep(1.05)
            self.records[key] = record
        return first_quantity(self.records[key], pair, bar)


def study(volume):
    raw = src.ARCHIVE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ref.ARCHIVE_HASH:
        raise ValueError("Entrada distinta de las cuatro semanas registradas")
    windows = json.loads(gzip.decompress(raw))["windows"]
    baseline = json.loads(ref.OUTPUT.read_bytes())
    weeks = {}
    for start in src.STARTS:
        times, rows, _ = quarters.align(windows[str(start)], start)
        scenarios = {}
        for scenario in ("paper_10bp", "sensitivity_80bp"):
            cost = ref.harness.SCENARIOS[scenario]
            old = baseline["weeks"][stamp(start)]["scenarios"][scenario][
                "realized_volume_cap"
            ]
            arms = {}
            for name in ("reserved", "passive"):
                kwargs = {
                    "return_tape": True,
                    "fill_participation": ref.PARTICIPATION,
                    "participation_volume": volume,
                }
                if name == "reserved":
                    result, events = quarters.run_rule(
                        times, rows, True, cost, **kwargs
                    )
                else:
                    result, events = quarters.buy_and_hold(times, rows, cost, **kwargs)
                for _, asset, _, units, _, _, origin in events["fills"]:
                    bar = rows[asset][(origin - times[0]) // src.INTERVAL]
                    if units > int(volume(asset, bar) * ref.PARTICIPATION * SCALE):
                        raise ValueError("Inventario superior al primer cruce")
                ledger = ref.reconcile(
                    result, events["fills"], times, rows, True, src.WARM
                )
                arms[name] = {
                    k: ledger[k]
                    for k in (
                        "marked_net_usd",
                        "buys",
                        "sells",
                        "actual_fees_usd",
                        "turnover_usd",
                        "max_marked_drawdown_pct",
                        "mean_close_exposure_pct",
                        "ending_inventory_usd",
                        "fill_trace_sha256",
                    )
                }
                arms[name]["whole_bar_marked_usd"] = old[name]["marked_net_usd"]
            scenarios[scenario] = arms
        weeks[stamp(start)] = scenarios
    return {
        "protocol_sha256": hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),
        "candle_sha256": ref.ARCHIVE_HASH,
        "source": tape.URL,
        "weeks": weeks,
        "openings": len(volume.records),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    group = cli.add_mutually_exclusive_group(required=True)
    group.add_argument("--capture", type=Path, metavar="CACHE")
    group.add_argument("--verify", action="store_true")
    args = cli.parse_args()
    if args.capture:
        if ARCHIVE.exists() or REPORT.exists():
            cli.error("La captura publicada ya existe.")
        args.capture.mkdir(parents=True, exist_ok=True)
        volume = FirstPrints({}, args.capture)
        result = study(volume)
        packed = gzip.compress(tape.canonical(volume.records), mtime=0)
        result["archive_sha256"] = hashlib.sha256(packed).hexdigest()
        with ARCHIVE.open("xb") as file:
            file.write(packed)
        with REPORT.open("x", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(result, indent=2, allow_nan=False) + "\n")
    else:
        published = json.loads(REPORT.read_bytes())
        packed = ARCHIVE.read_bytes()
        if hashlib.sha256(packed).hexdigest() != published["archive_sha256"]:
            raise ValueError("Huella de cinta distinta")
        result = study(FirstPrints(json.loads(gzip.decompress(packed))))
        if {**result, "archive_sha256": published["archive_sha256"]} != published:
            raise ValueError("La cartera reconstruida difiere de la publicada")
    print(result["openings"], "aperturas", len(result["weeks"]), "semanas")


if __name__ == "__main__":
    main()
