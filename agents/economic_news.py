"""Classify original headlines and summaries before translation or agent comparison."""
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlsplit


_TOPICS = {
    "Política monetaria": r"inflacion|inflation|inflazione|inflacao|monetary policy|politica monetaria|politique monetaire|geldpolitik|interest rates?|tipos? de interes|tasas? de interes|rate (?:cuts?|hikes?)|decision de tipos|fed funds|zins(?:satz|en)|taux d.interet|monetary policy statement",
    "Actividad económica": r"econom(?:y|ies|ia|ias|ic|ics|ico|ica|icos|icas|ique)|pib|gdp|recesion|recession|unemployment|desempleo|chomage|arbeitslosigkeit|salarios?|wages?|cost of living|coste de vida|costo de vida|precios? al consumidor|consumer prices?|payrolls?",
    "Mercados y finanzas": r"financial markets?|mercados? financieros?|bolsas? de valores|stock markets?|share prices?|acciones bursatiles|bonos (?:soberanos|del tesoro)|government bonds?|bond yields?|treasury yields?|divisas?|forex|hipotecas?|mortgages?|deuda (?:publica|soberana)|sovereign debt|financial stability|estabilidad financiera|bitcoin|ethereum|criptomonedas?|cryptocurrenc(?:y|ies)|banking|bancario|bancaria|credit markets?|bursatil(?:es)?|s&p 500|nasdaq|ibex 35|wall street",
    "Empresas y empleo": r"earnings|quarterly profits?|beneficios? (?:netos?|empresariales)|facturacion|ingresos trimestrales|quarterly revenue|layoffs?|despidos?|bankrupt(?:cy|cies)|quiebras?|insolvenc(?:y|ia)|mergers?|fusiones? empresariales|(?:billion|million|bn) (?:rail |supply |investment )?(?:deal|contract|takeover)|retail sales|ventas minoristas|business investment|inversion empresarial",
    "Comercio y fiscalidad": r"tariffs?|aranceles?|export(?:s|aciones)?|imports|importaciones|trade (?:deficit|surplus|deal|war|sanctions)|sanciones economicas|presupuesto (?:publico|estatal)|fiscal policy|politica fiscal|impuestos?|tax(?:es| cuts?| rates?| hikes?)|trade balance",
    "Energía y materias primas": r"petrol prices?|diesel prices?|fuel prices?|natural gas prices?|oil prices?|crude prices?|gas prices?|petroleum exports?|precio[s]? (?:del? |de la |de los )?(?:petroleo|gas|oro|plata|energia|electricidad|crudo)|commodity prices?|opec\+?|opep|barril de (?:brent|crudo)|supply of oil",
}
PATTERNS = {name: re.compile(r"\b(?:" + expr + r")\b") for name, expr in _TOPICS.items()}


def topics(article):
    raw = article["title"] + " " + (article.get("summary") or "")
    text = "".join(c for c in unicodedata.normalize("NFKD", raw.casefold())
                   if not unicodedata.combining(c))
    return [name for name, pattern in PATTERNS.items() if pattern.search(text)]


def economic_panel(records, now):
    from agents import editorial
    from agents.sources import news_view
    from agents.evidence import stamp
    from agents.research import NEWS_DESKS, official_record

    cutoff = datetime.fromtimestamp(now, timezone.utc).isoformat()
    panel = editorial.decorate(news_view(records.get("news"), now), records.get("editorial"), now)
    international = panel["editorial"]
    panel = editorial.decorate(panel, records.get("mundo"), now)
    panel["mundo"] = {**panel["editorial"], "source": "BBC News Mundo"}
    panel["editorial"] = international
    panel["market_feeds"] = []
    for kind, (source, _, _) in editorial.MARKET_FEEDS.items():
        record = records.get(kind)
        captured = record["timestamp"] if record else None
        received = (datetime.fromtimestamp(captured, timezone.utc).isoformat()
                    if captured is not None and captured <= now else None)
        status = "fresh" if received and now - captured < 3600 else "stale" if received else "unavailable"
        panel["market_feeds"].append(dict(source=source, status=status, received_at=received))
        if status != "fresh":
            continue
        for article in record["data"]:
            published = article["published_at"]
            age = now - datetime.fromisoformat(published).timestamp()
            if published <= received and 0 <= age < editorial.MARKET_MAX_AGE_S:
                # Require market relevance in the headline itself on the broader desks.
                if topics({"title": article["title"]}):
                    panel["items"].append(dict(article, source=source, received_at=received))
    policy, received = official_record(records, "policy_news", cutoff)
    for row in policy.get("items", []) if isinstance(policy, dict) else policy:
        captured = row.get("captured_at") or row.get("received_at") or received
        if isinstance(captured, (float, int)):
            captured = datetime.fromtimestamp(captured, timezone.utc).isoformat()
        published = row.get("published")
        if not published or not captured or not stamp(published) <= stamp(captured) <= cutoff:
            continue
        url = urlsplit(row.get("url", ""))
        domain = (url.hostname or "").lower()
        family = next((v[0] for d, v in NEWS_DESKS.items() if domain == d or domain.endswith("." + d)), None)
        if family and url.scheme == "https" and row.get("title"):
            panel["items"].append(dict(row, source=family, published_at=stamp(published), received_at=stamp(captured)))
    selected = {}
    for article in panel["items"]:
        labels = topics(article)
        if article["source"].startswith("BBC"):
            age = now - datetime.fromisoformat(article["published_at"]).timestamp()
            if not 0 <= age < editorial.MARKET_MAX_AGE_S or not topics({"title": article["title"]}):
                continue
        if labels:
            selected.setdefault(article["url"], dict(article, economic_topics=labels))
    panel["items"] = sorted(selected.values(), key=lambda row: row["published_at"], reverse=True)
    return panel
