"""Titulares de economía y miniaturas elegidas por su editor en el RSS público."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
import hashlib
import math
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree

FEED = "https://feeds.bbci.co.uk/news/business/rss.xml"
SPANISH_FEED = "https://feeds.bbci.co.uk/mundo/rss.xml"
SOURCE = "BBC News Business"
MARKET_FEEDS = {
    "economy_guardian": ("The Guardian", "www.theguardian.com", "https://www.theguardian.com/business/economics/rss"),
    "economy_le_monde": ("Le Monde", "www.lemonde.fr", "https://www.lemonde.fr/en/economy/rss_full.xml"),
    "markets_coindesk": ("CoinDesk", "www.coindesk.com", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
}
# Isolated from global sentiment. These feeds drive issuer reviews only.
ISSUER_FEEDS = {
    "tech_cnbc": ("CNBC", "www.cnbc.com", "https://www.cnbc.com/id/19854910/device/rss/rss.html"),
    "stocks_marketwatch": ("MarketWatch", "www.marketwatch.com", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    "issuer_nvidia": ("NVIDIA", "blogs.nvidia.com", "https://nvidianews.nvidia.com/releases.xml"),
}
RSS_FEEDS = {**MARKET_FEEDS, **ISSUER_FEEDS}
MARKET_MAX_AGE_S = 24 * 3600
MEDIA = "{http://search.yahoo.com/mrss/}"


def allowed_photo(url):
    return (
        isinstance(url, str)
        and re.fullmatch(
            r"https://ichef\.bbci\.co\.uk/(?:ace|news)/[A-Za-z0-9._~/%-]+\.(?:jpeg|jpg|webp|png)",
            url,
            re.I,
        )
        is not None
    )


def photo_id(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def parse(raw, language="en", *, domain=None):
    records = []
    seen = set()
    for elem in ElementTree.fromstring(raw).findall("channel/item")[:40]:
        try:
            parts = urlsplit((elem.findtext("link") or "").strip())
            if (
                parts.scheme != "https"
                or not (
                    parts.netloc == domain if domain else
                    parts.netloc in ("www.bbc.com", "www.bbc.co.uk")
                    and parts.path.startswith("/mundo/" if language == "es" else "/news/")
                )
            ):
                continue
            url = parts._replace(fragment="", query="").geturl()
            title = " ".join((elem.findtext("title") or "").split())[:400]
            published = parsedate_to_datetime(elem.findtext("pubDate"))
            if not title or url in seen or published.utcoffset() is None:
                continue
            row = dict(
                title=title,
                url=url,
                language=language,
                published_at=published.astimezone(timezone.utc).isoformat(),
                summary=" ".join((elem.findtext("description") or "").split())[:450],
            )
            thumb = elem.find(MEDIA + "thumbnail")
            if thumb is not None and allowed_photo(thumb.get("url")):
                row["thumbnail"] = thumb.get("url")
            records.append(row)
            seen.add(url)
        except ValueError, TypeError, OverflowError:
            continue
    if not records:
        raise ValueError("El boletín editorial está vacío")
    return records


def decorate(news, record, now):
    out = {
        **news,
        "editorial": {"source": SOURCE, "received_at": None, "status": "unavailable"},
    }
    if not record:
        return out
    captured = float(record["timestamp"])
    if not math.isfinite(captured) or captured > now:
        return out
    received = datetime.fromtimestamp(captured, timezone.utc).isoformat()
    items = list(news["items"])
    for article in record["data"]:
        if article["published_at"] > received:
            continue
        story = {k: article[k] for k in ("title", "url", "summary", "published_at")}
        url = article.get("thumbnail")
        if allowed_photo(url):
            story["image_url"] = "/api/news/photo/" + photo_id(url)
        language = article.get("language", "en")
        items.append(
            {
                **story,
                "language": language,
                "source": "BBC News Mundo" if language == "es" else SOURCE,
                "received_at": received,
            }
        )
    out["items"] = sorted(items, key=lambda row: row["published_at"], reverse=True)
    out["editorial"].update(
        received_at=received, status="fresh" if now - captured < 3600 else "stale"
    )
    return out


@lru_cache(maxsize=64)
def read_photo(url):
    from agents.sources import read_public

    if not allowed_photo(url):
        raise ValueError("Miniatura ajena al boletín")
    body = read_public(url, 512_000)
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", body
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", body
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp", body
    raise ValueError("Formato de miniatura desconocido")
