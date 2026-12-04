"""Descarga explícita de fuentes públicas de investigación; nunca se llama desde el motor."""

import csv
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import io
import json
from pathlib import Path
from urllib.request import urlopen, Request
from xml.etree import ElementTree

SEC = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
RSS = "https://www.ecb.europa.eu/rss/press.html"
FX = "https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A?startPeriod=2024-01-01&endPeriod=2025-12-31&format=csvdata"


def fetch(url):
    with urlopen(
        Request(url, headers={"User-Agent": "Qunbit private public-data research"}),
        timeout=30,
    ) as reply:
        return reply.read(15_000_000)


def main(path):
    sec, press, fx = map(fetch, [SEC, RSS, FX])
    facts = json.loads(sec)["facts"]["us-gaap"]
    balance = {}
    for tag in (
        "Assets",
        "Liabilities",
        "StockholdersEquity",
        "Revenues",
        "NetIncomeLoss",
    ):
        name = tag
        if tag == "Revenues":
            name = "RevenueFromContractWithCustomerExcludingAssessedTax"
        candidates = [
            r
            for r in facts[name]["units"]["USD"]
            if r["form"] == "10-K"
            and r["end"] == "2025-09-27"
            and r["fy"] == 2025
            and ("start" not in r or r["start"] == "2024-09-29")
        ]
        if not candidates:
            raise ValueError(f"Falta {name}")
        row = min(candidates, key=lambda r: r["filed"])
        balance[tag] = row["val"]
    news = [
        {
            "title": " ".join(i.findtext("title").split()),
            "url": i.findtext("link"),
            "published": parsedate_to_datetime(i.findtext("pubDate"))
            .astimezone(timezone.utc)
            .isoformat(),
        }
        for i in ElementTree.fromstring(press).findall("channel/item")[:24]
    ]
    rows = [
        [r["TIME_PERIOD"], float(r["OBS_VALUE"])]
        for r in csv.DictReader(io.StringIO(fx.decode("utf-8-sig")))
        if r["OBS_STATUS"] == "A" and r["CURRENCY"] == "USD"
    ]
    out = {
        "retrieved": datetime.now(timezone.utc).isoformat(),
        "financial": {
            "issuer": "Apple Inc.",
            "period_end": "2025-09-27",
            "filed": row["filed"],
            "accession": row["accn"],
            "source": SEC,
            **balance,
        },
        "news": news,
        "news_source": RSS,
        "usd_per_eur": rows,
        "fx_source": FX,
        "upstream_sha256": {
            url: sha256(raw).hexdigest()
            for url, raw in zip([SEC, RSS, FX], [sec, press, fx])
        },
    }
    path.write_text(
        json.dumps(out, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
    )
    print(
        "Titulares:",
        len(news),
        "referencias:",
        len(rows),
        "archivo SHA256 LF:",
        sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    main(parser.parse_args().destination)
