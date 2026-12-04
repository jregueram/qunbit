"""Captura explícita de la referencia EUR/CHF más reciente del BCE (solo lectura)."""

import argparse
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
import io
from pathlib import Path
from urllib.request import Request, urlopen
from memory.core import Memory
from backend.authority import exclusive

SOURCE = "https://data-api.ecb.europa.eu/service/data/EXR/D.CHF.EUR.SP00.A?lastNObservations=1&format=csvdata"


def parse(raw, now):
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    if len(rows) != 1:
        raise ValueError("Se esperaba exactamente una referencia")
    row = rows[0]
    if row["CURRENCY"] != "CHF" or row["CURRENCY_DENOM"] != "EUR" or row["FREQ"] != "D":
        raise ValueError("Serie inesperada")
    day = date.fromisoformat(row["TIME_PERIOD"])
    price = Decimal(row["OBS_VALUE"])
    if not price.is_finite() or not 0 < price < 100 or day > now.date():
        raise ValueError("Referencia inválida")
    return {
        "day": day.isoformat(),
        "chf_per_eur": str(price),
        "kind": "reference_daily",
        "executable": False,
        "publication_time": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    args = parser.parse_args()
    with urlopen(
        Request(
            SOURCE, headers={"Accept": "text/csv", "User-Agent": "invest-ai-research"}
        ),
        timeout=15,
    ) as response:
        raw = response.read(32769)
    if len(raw) > 32768:
        raise ValueError("Respuesta demasiado grande")
    now = datetime.now(timezone.utc)
    fact = parse(raw, now)
    # Hora de disponibilidad local. Una revisión se conserva como otra captura.
    with exclusive(args.data):
        Memory(args.data / "memory.sqlite3").remember(
            "BCE:" + now.isoformat(), "macro", now.isoformat(), SOURCE, fact
        )
    print(
        fact["day"],
        fact["chf_per_eur"],
        "CHF/EUR, referencia observada",
        now.isoformat(),
    )


if __name__ == "__main__":
    main()
