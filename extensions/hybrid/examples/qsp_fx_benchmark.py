"""Reproduce the dated EUR/CHF option example with an explicit historical cutoff."""
import csv
import hashlib
import json
import math
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
from qunbit_extension.qsp_pricing import european_qsp


def benchmark():
    dataset = HERE.parents[3] / "research_data/ecb_chf_eur_2024_2025.csv"
    cutoff = date(2024, 2, 2)
    with dataset.open(encoding="utf-8-sig", newline="") as stream:
        rows = [r for r in csv.DictReader(stream) if date.fromisoformat(r["date"]) <= cutoff]
    rows = sorted(rows,key=lambda row: row["date"])[-21:]
    if len(rows) != 21 or rows[-1]["date"] != cutoff.isoformat():
        raise ValueError("Missing or short historical window")
    prices = [float(r["chf_per_eur"]) for r in rows]
    returns = [math.log(b/a) for a,b in zip(prices,prices[1:])]
    observed = datetime.combine(cutoff,datetime.max.time(),tzinfo=timezone.utc)
    result = european_qsp(spot=prices[-1],strike=prices[-1],volatility=statistics.stdev(returns)*math.sqrt(252),
                          rate=0.,dividend=0.,observed_at=observed,as_of=observed,
                          expires_at=observed+timedelta(days=30),option="call",steps=48,degree=32,
                          shots=65536,seed=2024)
    result.update(data_file=dataset.name,data_sha256=hashlib.sha256(dataset.read_bytes()).hexdigest(),
                  first_observation=rows[0]["date"],last_observation=rows[-1]["date"],
                  realized_volatility_window=20,
                  rate_assumption="Both currency rates fixed at zero for this benchmark",
                  scope="Retrospective historical ECB reference rates. Archived revisions and intraday release times unverified. Hypothetical European option, no observed option premium.")
    return result


if __name__ == "__main__":
    print(json.dumps(benchmark(),indent=2,allow_nan=False))
