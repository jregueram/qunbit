"""Series y comunicados públicos utilizados por las fichas de análisis."""

import csv
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
import io
import json
import math
from urllib.parse import urlsplit
from xml.etree import ElementTree

NY_FED = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/50.json"
ECB_RATE = "https://data-api.ecb.europa.eu/service/data/FM/D.U2.EUR.4F.KR.DFR.LEV?lastNObservations=100&format=csvdata"
POLICY = {
    "Reserva Federal": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "Banco Nacional Suizo": "https://www.snb.ch/public/rss/en/pressrel",
}
NETWORK = {
    a: "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics?assets="
    + a.lower()
    + "&metrics=AdrActCnt,TxCnt&frequency=1d&page_size=44&paging_from=end"
    for a in ("BTC", "ETH")
}
ENDPOINTS = {NY_FED, ECB_RATE, *POLICY.values(), *NETWORK.values()}


def rates(transport, today):
    result = {}
    for key, url, name in (
        ("fed_rate", NY_FED, "Reserva Federal de Nueva York · EFFR"),
        ("ecb_rate", ECB_RATE, "BCE · facilidad de depósito"),
    ):
        try:
            raw = transport(url, 300_000)
            if key == "fed_rate":
                points = [
                    (r["effectiveDate"], r["percentRate"])
                    for r in json.loads(raw)["refRates"]
                    if r.get("type") == "EFFR"
                ]
            else:
                points = [
                    (r["TIME_PERIOD"], r["OBS_VALUE"])
                    for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
                    if r.get("KEY") == "FM.D.U2.EUR.4F.KR.DFR.LEV"
                    and r.get("OBS_STATUS") == "A"
                ]
            dated = {date.fromisoformat(d): float(v) for d, v in points}
            result[key] = [
                dict(date=d.isoformat(), value=v, source=name, url=url)
                for d, v in sorted(dated.items())
                if d <= today and math.isfinite(v)
            ]
        except OSError, ValueError, TypeError, KeyError:
            continue
    if not any(result.values()):
        raise ValueError("Sin series de tipos oficiales")
    return result


def bulletins(transport, now):
    stories = {}
    for source, url in POLICY.items():
        try:
            raw = transport(url, 400_000)
            for item in ElementTree.fromstring(raw).findall("./channel/item")[:40]:
                try:
                    link = (item.findtext("link") or "").strip()
                    title = " ".join((item.findtext("title") or "").split())[:500]
                    adr = urlsplit(link)
                    if (
                        adr.scheme != "https"
                        or adr.netloc != urlsplit(url).netloc
                        or not title
                    ):
                        continue
                    rss_date = item.findtext("pubDate")
                    when = (
                        parsedate_to_datetime(rss_date)
                        if rss_date
                        else datetime.fromisoformat(
                            item.findtext("{http://purl.org/dc/elements/1.1/}date")
                        )
                    )
                    if when.utcoffset() is None or when.timestamp() > now:
                        continue
                    stories[link] = dict(
                        title=title,
                        url=link,
                        published=when.astimezone(timezone.utc).isoformat(),
                        source=source,
                        received_at=datetime.fromtimestamp(
                            now, timezone.utc
                        ).isoformat(),
                    )
                except TypeError, ValueError, OverflowError:
                    continue
        except OSError, ValueError, ElementTree.ParseError:
            continue
    if not stories:
        raise ValueError("Sin comunicados primarios verificables")
    return sorted(stories.values(), key=lambda x: x["published"], reverse=True)


def activity(transport, today):
    chains = {}
    for asset, url in NETWORK.items():
        try:
            samples = {}
            for row in json.loads(transport(url, 250_000))["data"]:
                if row.get("asset") != asset.lower():
                    continue
                day = date.fromisoformat(row["time"][:10])
                # Un punto diario solo es conocido tras el cierre de su día UTC.
                if day >= today or not row.get("AdrActCnt") or not row.get("TxCnt"):
                    continue
                addresses, tx = int(row["AdrActCnt"]), int(row["TxCnt"])
                if min(addresses, tx) < 0:
                    continue
                samples[day] = dict(
                    date=day.isoformat(), transactions=tx, active_addresses=addresses
                )
            if samples:
                chains[asset] = [samples[d] for d in sorted(samples)]
        except OSError, TypeError, ValueError, KeyError:
            continue
    if not chains:
        raise ValueError("Sin observaciones de red cerradas")
    return chains
