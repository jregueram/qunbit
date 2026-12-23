"""Worker de lectura pública. La cuenta, los informes y la identidad nunca salen del proceso."""

from datetime import datetime, timezone, date
from email.utils import parsedate_to_datetime
from pathlib import Path
import csv
import certifi
import ssl
from urllib.request import HTTPSHandler
import hashlib
import io
import json
import math
import threading
import time
from urllib.request import build_opener, Request, HTTPRedirectHandler
from xml.etree import ElementTree
from agents.fetch_archive import RSS, SEC
from agents import editorial, venues, research_sources

FX = {
    c: f"https://data-api.ecb.europa.eu/service/data/EXR/D.{c}.EUR.SP00.A?lastNObservations=128&format=csvdata"
    for c in ("CHF", "USD")
}
NEWS_MAX_AGE_S = 3600
NEWS_REFRESH_S = 1800
ECB = "Banco Central Europeo"


class StrictEndpoint(HTTPRedirectHandler):
    def redirect_request(self, *_):
        raise ValueError("Redirección no permitida")


def fetch(url, limit):
    if url not in (RSS, SEC, editorial.FEED, editorial.SPANISH_FEED, venues.BITSTAMP_BOOK, *FX.values(),
                   *research_sources.ENDPOINTS, *(feed[2] for feed in editorial.RSS_FEEDS.values())):
        raise ValueError("Origen no permitido")
    return read_public(url,limit)

# Windows can lack the issuer of the ECB certificate in a fresh installation.
# Use the maintained public CA bundle and retain HTTPS hostname verification.
PUBLIC_TLS = ssl.create_default_context(cafile=certifi.where())


def read_public(url,limit):
    with build_opener(StrictEndpoint(), HTTPSHandler(context=PUBLIC_TLS)).open(
        Request(url, headers={"User-Agent": "Qunbit/0.2 (public research)"}), timeout=5
    ) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Respuesta demasiado grande")
    return raw


def filings(raw, *, history=False, asof=None):
    asof=asof or datetime.now(timezone.utc).date()
    facts = json.loads(raw)["facts"]["us-gaap"]
    tags = {
        "Assets": "Assets",
        "Liabilities": "Liabilities",
        "StockholdersEquity": "StockholdersEquity",
        "Revenues": "RevenueFromContractWithCustomerExcludingAssessedTax",
        "NetIncomeLoss": "NetIncomeLoss",
    }
    candidates = {}
    for short, long in tags.items():
        vals = {}
        for r in facts[long]["units"]["USD"]:
            if (
                r["form"] != "10-K"
                or r.get("fp") != "FY"
                or not math.isfinite(r["val"])
            ):
                continue
            if (
                "start" in r
                and not 355
                <= (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days
                <= 373
            ):
                continue
            vals[(r["end"], r["filed"], r["accn"])] = r["val"]
        candidates[short] = vals
    matched = set.intersection(*(set(v) for v in candidates.values()))
    if not matched:
        raise ValueError("Sin balance anual completo")
    periods={}
    for end,filed,accn in sorted(matched):
        if date.fromisoformat(end)>date.fromisoformat(filed) or date.fromisoformat(filed)>asof:continue
        if end in periods:continue
        periods[end]=dict(issuer="Apple Inc.",period_end=end,filed=filed,accession=accn,source=SEC,
                          url="https://www.sec.gov/Archives/edgar/data/320193/"+accn.replace("-","")+"/"+accn+"-index.htm",
                          **{k:v[(end,filed,accn)] for k,v in candidates.items()})
    if not periods:raise ValueError("Sin cuentas anuales disponibles a esa fecha")
    rows=list(periods.values())[-5:]
    return rows if history else rows[-1]


def headlines(raw):
    news = []
    for r in ElementTree.fromstring(raw).findall("channel/item")[:32]:
        url = (r.findtext("link") or "").strip()
        title = " ".join((r.findtext("title") or "").split())[:500]
        if not title or not url.startswith("https://www.ecb.europa.eu/"):
            continue
        try:
            published = parsedate_to_datetime(r.findtext("pubDate"))
            if published.utcoffset() is None:
                continue
        except ValueError, TypeError, OverflowError:
            continue
        news.append(
            dict(
                title=title,
                url=url,
                published=published.astimezone(timezone.utc).isoformat(),
            )
        )
    if not news:
        raise ValueError("Sin noticias verificables")
    return news


def news_view(record=None, now=None):
    """Publicaciones conocidas al recibir el RSS. La copia distribuida nunca autoriza compras."""
    from agents.evidence import archive, stamp

    now = time.time() if now is None else float(now)
    view = dict(
        source=ECB,
        source_url=RSS,
        status="unavailable",
        received_at=None,
        archived_at=None,
        age_s=None,
        max_age_s=NEWS_MAX_AGE_S,
        fresh=False,
        items=[],
    )

    def items(payload, captured, received):
        result = []
        seen = set()
        for row in payload:
            try:
                published = stamp(row["published"])
                url, title = row["url"], row["title"].strip()
                if (
                    not title
                    or published > captured
                    or url in seen
                    or not url.startswith("https://www.ecb.europa.eu/")
                ):
                    continue
                result.append(
                    dict(
                        title=title,
                        url=url,
                        published_at=published,
                        source=ECB,
                        received_at=received,
                    )
                )
                seen.add(url)
            except TypeError, KeyError, ValueError, AttributeError:
                continue
        return sorted(result, key=lambda row: row["published_at"], reverse=True)

    if record:
        try:
            captured = float(record["timestamp"])
            age = now - captured
            if 0 <= age and math.isfinite(age):
                received = datetime.fromtimestamp(captured, timezone.utc).isoformat()
                parsed = items(record["data"], received, received)
                if parsed:
                    fresh = age < NEWS_MAX_AGE_S
                    view.update(
                        status="fresh" if fresh else "stale",
                        received_at=received,
                        age_s=int(age),
                        fresh=fresh,
                        items=parsed,
                    )
                    return view
        except OSError, ValueError, KeyError, TypeError, OverflowError:
            pass
    try:
        archived = archive()
        captured = stamp(archived["retrieved"])
        age = now - datetime.fromisoformat(captured).timestamp()
        if age >= 0:
            parsed = items(archived["news"], captured, None)
            if parsed:
                view.update(
                    status="archive", archived_at=captured, age_s=int(age), items=parsed
                )
    except OSError, ValueError, KeyError, TypeError, OverflowError:
        pass
    return view


def fx_rows(raw, c):
    out = {}
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        if (
            row["CURRENCY"] != c
            or row["CURRENCY_DENOM"] != "EUR"
            or row["OBS_STATUS"] != "A"
        ):
            continue
        day = date.fromisoformat(row["TIME_PERIOD"])
        rate = float(row["OBS_VALUE"])
        if math.isfinite(rate) and rate > 0:
            out[day.isoformat()] = rate
    if len(out) < 83:
        raise ValueError("Faltan sesiones FX")
    return out


class SourceCache:
    def __init__(self, path, transport=fetch):
        self.path = Path(path)
        self.transport = transport
        self.lock = threading.Lock()
        self.thread = None
        self.stop = threading.Event()
        self.next_try = 0
        self.records = {}
        self.failures = {}
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.records = {
                    k: v
                    for k, v in raw.items()
                    if isinstance(v, dict)
                    and v.get("digest") == self.digest(v.get("data"))
                    and isinstance(v.get("timestamp"), (float, int))
                    and math.isfinite(v["timestamp"])
                    and k in ("financial", "news", "fx", "editorial", "mundo", "fundamentals",
                              "official_macro", "policy_news", "network_activity", *editorial.RSS_FEEDS)
                }
            except OSError, ValueError, TypeError, AttributeError:
                pass

    @staticmethod
    def digest(obj):
        return hashlib.sha256(
            json.dumps(obj, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()

    def schedule(self):
        with self.lock:
            if (
                self.stop.is_set()
                or time.monotonic() < self.next_try
                or (self.thread and self.thread.is_alive())
            ):
                return
            self.next_try = time.monotonic() + 15
            self.thread = threading.Thread(
                target=self.refresh, name="qunbit-public-research", daemon=True
            )
            self.thread.start()

    def refresh(self):
        for kind, ttl in (
            ("venue_book", 15),
            ("news", NEWS_REFRESH_S),
            ("editorial", 900),
            ("mundo", 900),
            *((kind, 900) for kind in editorial.MARKET_FEEDS),
            ("fx", 14400),
            ("financial", 7 * 86400),
            ("fundamentals", 86400),
            ("official_macro", 14400),
            ("policy_news", 1800),
            ("network_activity", 14400),
            *((kind, 600) for kind in editorial.ISSUER_FEEDS),
        ):
            if self.stop.is_set():
                break
            record = self.records.get(kind)
            failure = self.failures.get(kind)
            if failure and 0 <= time.time()-failure["at"] < min(ttl,300):
                continue
            if record and 0 <= time.time() - record["timestamp"] < ttl:
                continue
            try:
                if kind == "venue_book":
                    result = venues.parse(self.transport(venues.BITSTAMP_BOOK,450_000))
                elif kind == "news":
                    result = headlines(self.transport(RSS, 500_000))
                elif kind=="editorial":
                    result=editorial.parse(self.transport(editorial.FEED,500_000))
                elif kind=="mundo":
                    result=editorial.parse(self.transport(editorial.SPANISH_FEED,500_000),"es")
                elif kind in editorial.RSS_FEEDS:
                    _, domain, url = editorial.RSS_FEEDS[kind]
                    result = editorial.parse(self.transport(url, 500_000), domain=domain)
                elif kind == "financial":
                    result = filings(self.transport(SEC, 12_000_000))
                elif kind == "fundamentals":
                    result = filings(self.transport(SEC,12_000_000),history=True)
                elif kind == "official_macro":
                    result = research_sources.rates(self.transport,datetime.now(timezone.utc).date())
                elif kind == "policy_news":
                    result = research_sources.bulletins(self.transport,time.time())
                elif kind == "network_activity":
                    result = research_sources.activity(self.transport,datetime.now(timezone.utc).date())
                else:
                    series = {
                        c: fx_rows(self.transport(u, 1_000_000), c)
                        for c, u in FX.items()
                    }
                    result = [
                        (d, series["CHF"][d], series["USD"][d])
                        for d in sorted(series["CHF"].keys() & series["USD"].keys())
                    ]
                    if len(result) < 83:
                        raise ValueError("Fechas no coincidentes")
                self.records = {
                    **self.records,
                    kind: {
                        "data": result,
                        "timestamp": time.time(),
                        "digest": self.digest(result),
                    },
                }
                if kind != "venue_book":
                    temp = self.path.with_suffix(".tmp")
                    durable = {k:v for k,v in self.records.items() if k != "venue_book"}
                    temp.write_text(json.dumps(durable, allow_nan=False), encoding="utf-8")
                    temp.replace(self.path)
                self.failures = {k:v for k,v in self.failures.items() if k != kind}
            except (OSError, ValueError, TypeError, KeyError, IndexError, ElementTree.ParseError) as exc:
                name = {"fx":"divisas BCE","news":"boletín BCE","editorial":"BBC Business","mundo":"BBC Mundo","financial":"SEC","venue_book":"libro de Bitstamp","fundamentals":"cuentas SEC","official_macro":"tipos oficiales","policy_news":"comunicados Fed/BNS","network_activity":"actividad de las redes"}.get(kind,kind)
                self.failures = {**self.failures, kind:dict(label=name+" ("+type(exc).__name__+")", at=time.time())}
                continue

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=12)
