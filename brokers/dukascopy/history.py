"""Importador de CSV histórico de ticks de JForex, hora UTC declarada en la cabecera."""

import csv
from datetime import datetime, timezone
from brokers.marketdata import tick


def read_ticks(stream, instrument):
    previous = None
    for row in csv.DictReader(stream):
        stamp = datetime.strptime(row["Gmt time"], "%d.%m.%Y %H:%M:%S.%f").replace(
            tzinfo=timezone.utc
        )
        if previous is not None and stamp < previous:
            raise ValueError("Ticks fuera de orden")
        previous = stamp
        yield tick(
            "Dukascopy CSV histórico",
            instrument,
            stamp.isoformat(),
            row["Bid"],
            row["Ask"],
        )
