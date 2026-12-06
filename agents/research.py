"""Causal research briefs. Method, comparator, individual sources and coverage."""

from datetime import date, datetime, timedelta, timezone
import math
import re
from statistics import fmean, pstdev
from urllib.parse import urlsplit


def moment(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def official_record(records, key, cutoff):
    record = (records or {}).get(key)
    if not record or record["timestamp"] > datetime.fromisoformat(cutoff).timestamp():
        return {}, None
    return record["data"], moment(record["timestamp"])


def reference(label, source, url, observed, published, received, scope, limit):
    return dict(
        etiqueta=label,
        fuente=source,
        url=url,
        fecha_observacion=observed,
        publicado=published,
        capturado=received,
        ambito=scope,
        limitacion=limit,
    )


def financial(raw):
    cutoff = raw.get("cutoff") or raw["filed"]
    asof = date.fromisoformat(cutoff[:10])
    keys = ("Assets", "Liabilities", "StockholdersEquity", "Revenues", "NetIncomeLoss")
    filings = {}
    for r in [*raw.get("comparators", []), raw]:
        if (
            r.get("issuer") != raw["issuer"]
            or str(r.get("filed", "")) > cutoff[:10]
            or not all(
                isinstance(r.get(k), (float, int)) and math.isfinite(r[k]) for k in keys
            )
            or min(r["Assets"], r["StockholdersEquity"], r["Revenues"]) <= 0
        ):
            continue
        if (
            r["period_end"] not in filings
            or filings[r["period_end"]]["filed"] <= r["filed"]
        ):
            filings[r["period_end"]] = r
    series = sorted(filings.values(), key=lambda r: r["period_end"])
    if not series:
        raise ValueError("Sin cuentas anuales publicadas al corte")
    r = series[-1]
    margin = r["NetIncomeLoss"] / r["Revenues"]
    gap = r["Assets"] - r["Liabilities"] - r["StockholdersEquity"]
    refs = []
    for doc in series[-2:]:
        accn = doc["accession"]
        url = doc.get("url") or (
            f"https://www.sec.gov/Archives/edgar/data/320193/{accn.replace('-', '')}/{accn}-index.htm"
            if doc["issuer"] == "Apple Inc."
            and re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accn)
            else doc.get("source")
        )
        refs.append(
            reference(
                f"Cuentas anuales de {doc['period_end']}",
                "SEC · " + doc["issuer"],
                url,
                doc["period_end"],
                doc["filed"],
                doc.get("captured_at") or raw.get("financial_capture"),
                "Ventas, beneficio, activos, pasivos y patrimonio en USD.",
                "Una empresa cotizada; estos datos no representan a BTC ni ETH.",
            )
        )
    metrics = dict(
        net_margin=margin,
        return_on_closing_equity=r["NetIncomeLoss"] / r["StockholdersEquity"],
        liabilities_to_assets=r["Liabilities"] / r["Assets"],
        balance_gap_usd=gap,
        filing=r["accession"],
        annual_periods=len(series),
        comparability="insuficiente",
        referencias=refs,
    )
    verdict = "Solo descripción del ejercicio. Falta un ejercicio anterior comparable."
    prev = series[-2] if len(series) > 1 else None
    if (
        prev
        and 350
        <= (
            date.fromisoformat(r["period_end"]) - date.fromisoformat(prev["period_end"])
        ).days
        <= 380
    ):
        sales = r["Revenues"] / prev["Revenues"] - 1
        change = margin - prev["NetIncomeLoss"] / prev["Revenues"]
        metrics.update(
            revenue_yoy=sales,
            margin_change_pp=change * 100,
            profit_change_usd=r["NetIncomeLoss"] - prev["NetIncomeLoss"],
            roe_average_equity=r["NetIncomeLoss"]
            / fmean([r["StockholdersEquity"], prev["StockholdersEquity"]]),
            comparability="dos ejercicios consecutivos",
        )
        verdict = (
            "Ventas y margen mejoraron frente al ejercicio anterior."
            if sales > 0 and change > 0
            else "Ventas y margen disminuyeron frente al ejercicio anterior."
            if sales < 0 and change < 0
            else "Las variaciones de ventas y margen son mixtas o planas."
        )
    if abs(gap) > max(1, r["Assets"] * 0.001):
        verdict = "Abstención sobre la tendencia. La identidad contable no concilia."
    elif (asof - date.fromisoformat(r["filed"])).days > 400:
        verdict = "Abstención sobre la situación actual. El último informe disponible tiene más de 400 días."
    networks = {}
    for asset, rows in raw.get("networks", {}).items():
        by_date = {item["date"]: item for item in rows if item["date"] < cutoff[:10]}
        last = sorted(by_date)[-14:]
        if len(last) < 14 or any(
            date.fromisoformat(b) - date.fromisoformat(a) != timedelta(days=1)
            for a, b in zip(last, last[1:])
        ):
            continue
        recent = {}
        for field in ("transactions", "active_addresses"):
            values = [by_date[d].get(field) for d in last]
            if not all(
                isinstance(x, (int, float)) and math.isfinite(x) and x >= 0
                for x in values
            ):
                continue
            before, after = fmean(values[:7]), fmean(values[7:])
            if before > 0:
                recent[field] = dict(
                    prior_7d=before, latest_7d=after, change=after / before - 1
                )
        if len(recent) != 2:
            continue
        old = (asof - date.fromisoformat(last[-1])).days > 3
        changes = [v["change"] for v in recent.values()]
        conclusion = (
            "Desactualizada"
            if old
            else "Ambos indicadores de actividad subieron"
            if min(changes) > 0
            else "Ambos indicadores de actividad bajaron"
            if max(changes) < 0
            else "Actividad mixta o estable"
        )
        networks[asset] = dict(
            **recent, first=last[0], last=last[-1], lectura=conclusion
        )
        refs.append(
            reference(
                f"Actividad diaria {asset}: dos ventanas de siete días",
                "Coin Metrics Community",
                "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics?assets="
                + asset.lower()
                + "&metrics=AdrActCnt,TxCnt&frequency=1d&start_time="
                + last[0]
                + "&end_time="
                + last[-1],
                last[-1],
                None,
                raw.get("network_capture"),
                "Transacciones y direcciones activas en la red " + asset + ".",
                "Las direcciones no son usuarios únicos y la actividad no determina el precio.",
            )
        )
    metrics.update(network_activity=networks, dictamen=verdict)
    return (
        f"{r['issuer']}, margen neto {margin:.2%} al cierre {r['period_end']}. "
        + verdict,
        metrics,
    )


RATE_META = {
    "fed_rate": (
        "Tasa efectiva de fondos federales USD",
        "Federal Reserve Bank of New York",
        "https://www.newyorkfed.org/markets/reference-rates/effr",
        "Tipo efectivo del mercado interbancario USD.",
    ),
    "ecb_rate": (
        "Facilidad de depósito EUR",
        "Banco Central Europeo",
        "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/key_ecb_interest_rates/html/index.en.html",
        "Tipo administrado de la facilidad de depósito del BCE.",
    ),
}


def macro(raw):
    cutoff = raw.get("cutoff") or raw["rows"][-1][0]
    rows = [r for r in raw["rows"] if r[0] <= cutoff[:10]][-61:]
    if len(rows) < 21:
        raise ValueError("Se requieren 21 observaciones diarias de divisas")
    window = rows[-21:]
    changes = [b[1] / a[1] - 1 for a, b in zip(window, window[1:])]
    chf = window[-1][1] / window[0][1] - 1
    usd = window[-1][2] / window[0][2] - 1
    rates = {}
    refs = [
        reference(
            "EUR/CHF y EUR/USD · referencia diaria",
            "Banco Central Europeo",
            "https://data.ecb.europa.eu/data/datasets/EXR",
            rows[-1][0],
            None,
            raw.get("fx_capture"),
            "Veinte cambios entre veintiuna sesiones publicadas.",
            "Los tipos de referencia diarios no son precios de ejecución.",
        )
    ]
    for key, (title, source, url, scope) in RATE_META.items():
        incoming = raw.get("policy", {}).get(key, [])
        if isinstance(incoming, dict):
            incoming = incoming.get("rows", incoming.get("data", []))
        readings = {}
        for r in incoming:
            d = r.get("date", "")
            if (
                not d
                or d > cutoff[:10]
                or str(r.get("published") or "") > cutoff
                or not isinstance(r.get("value"), (int, float))
                or not math.isfinite(r["value"])
            ):
                continue
            readings[d] = r
        dates = sorted(readings)
        if not dates:
            continue
        latest = readings[dates[-1]]
        before = next(
            (
                readings[d]
                for d in reversed(dates[:-1])
                if readings[d]["value"] != latest["value"]
            ),
            None,
        )
        rates[key] = dict(
            value_pct=latest["value"],
            date=dates[-1],
            observations=len(dates),
            last_change_pp=latest["value"] - before["value"] if before else None,
        )
        refs.append(
            reference(
                title,
                latest.get("source", source),
                latest.get("url", url),
                dates[-1],
                latest.get("published"),
                latest.get("captured_at") or raw.get("policy_capture"),
                scope,
                "Un tipo de mercado y un tipo administrado tienen definiciones distintas.",
            )
        )
    gap = None
    verdict = (
        "Abstención sobre el diferencial monetario. Falta una de las dos referencias."
    )
    if len(rates) == 2:
        observation = date.fromisoformat(cutoff[:10])
        if any(
            (observation - date.fromisoformat(r["date"])).days > 7
            for r in rates.values()
        ):
            verdict = "Abstención sobre el diferencial actual. Al menos una referencia monetaria tiene más de siete días."
        elif (observation - date.fromisoformat(rows[-1][0])).days > 7:
            verdict = "Abstención sobre la combinación con divisas. La referencia de cambio está desactualizada."
        else:
            gap = rates["fed_rate"]["value_pct"] - rates["ecb_rate"]["value_pct"]
            verdict = f"La tasa efectiva USD menos la facilidad de depósito EUR es {gap:+.2f} puntos porcentuales."
    return f"En veinte sesiones EUR/CHF varió {chf:.2%} y EUR/USD {usd:.2%}.", dict(
        eur_chf_change=chf,
        eur_usd_change=usd,
        end=rows[-1][0],
        realized_daily_vol=pstdev(changes),
        policy_rates=rates,
        usd_eur_spread_pp=gap,
        referencias=refs,
        dictamen=verdict,
    )


NEWS_DESKS = {
    "ecb.europa.eu": ("Banco Central Europeo", "institucional"),
    "federalreserve.gov": ("Reserva Federal", "institucional"),
    "newyorkfed.org": ("Reserva Federal de Nueva York", "institucional"),
    "snb.ch": ("Banco Nacional Suizo", "institucional"),
    "bbc.co.uk": ("BBC", "editorial"),
    "bbc.com": ("BBC", "editorial"),
    "theguardian.com": ("The Guardian", "editorial"),
    "lemonde.fr": ("Le Monde", "editorial"),
    "coindesk.com": ("CoinDesk", "editorial"),
}
STOP = set(
    "about after amid announces business central decision economic economy first from latest market monetary news policy reports rising their those with banco central comunicado datos decisión economía entre para por sobre tras una unas unos cuál esto esta los las del que interest rates rate hike cut recorte subida tipo tipos".split()
)
UP = re.compile(r"\b(hik\w*|rais\w*|aument\w*|subid\w*|eleva\w*)\b", re.I)
DOWN = re.compile(r"\b(cut\w*|lower\w*|recort\w*|redu\w*|baja\w*)\b", re.I)


def news_evidence(rows):
    from agents.economic_news import topics
    seen = set()
    stories = []
    counts = {}
    desks = {}
    discarded = 0
    for row in sorted(rows, key=lambda x: x["published"], reverse=True):
        parsed = urlsplit(row["url"])
        domain = (parsed.hostname or "").lower()
        family = next(
            (
                v
                for d, v in NEWS_DESKS.items()
                if domain == d or domain.endswith("." + d)
            ),
            None,
        )
        if not family or parsed.scheme != "https":
            discarded += 1
            continue
        url = parsed._replace(fragment="", query="").geturl()
        title = " ".join(row["title"].split())
        key = (family[0], title.casefold())
        if url in seen or key in seen:
            continue
        seen.update((url, key))
        flags = topics(row)
        if not flags:
            discarded += 1
            continue
        for flag in flags:
            counts[flag] = counts.get(flag, 0) + 1
        desks[family[0]] = desks.get(family[0], 0) + 1
        words = {
            w
            for w in re.findall(r"[^\W\d_]+", title.casefold())
            if len(w) > 3 and w not in STOP
        }
        direction = (bool(UP.search(title)), bool(DOWN.search(title)))
        actors = {
            name
            for name, pattern in (
                ("Fed", r"\b(fed|federal reserve|reserva federal)\b"),
                ("BCE", r"\b(bce|ecb|european central bank)\b"),
                ("BNS", r"\b(snb|bns|swiss national bank)\b"),
            )
            if re.search(pattern, title, re.I)
        }
        stories.append(
            dict(
                row=row,
                family=family[0],
                kind=family[1],
                url=url,
                words=words,
                direction=direction,
                topics=flags,
                actors=actors,
                at=datetime.fromisoformat(row["published"]).timestamp(),
            )
        )
    if not stories:
        raise ValueError("Sin publicaciones de las fuentes identificadas")
    overlaps = []
    conflicts = 0
    for i, first in enumerate(stories):
        for other in stories[i + 1 :]:
            if first["at"] - other["at"] > 48 * 3600:
                break
            if first["family"] == other["family"] or not set(first["topics"]) & set(
                other["topics"]
            ):
                continue
            if (
                first["actors"]
                and other["actors"]
                and first["actors"].isdisjoint(other["actors"])
            ):
                continue
            shared = first["words"] & other["words"]
            if (
                len(shared) < 3
                or len(shared) / max(1, min(len(first["words"]), len(other["words"])))
                < 0.5
            ):
                continue
            opposing = {first["direction"], other["direction"]} == {
                (True, False),
                (False, True),
            }
            conflicts += int(opposing)
            overlaps.append(
                dict(
                    urls=[first["url"], other["url"]],
                    fuentes=[first["family"], other["family"]],
                    discrepancia=opposing,
                )
            )
    tagged = [s for s in stories if s["topics"]]
    primary = sum(s["kind"] == "institucional" for s in stories)
    if conflicts:
        verdict = "Abstención sobre la dirección. Hay publicaciones coincidentes con expresiones opuestas que requieren revisión."
    elif not any(
        s["row"].get("fresh")
        and s["row"].get("received_at")
        and datetime.fromisoformat(s["row"]["received_at"]).timestamp() - s["at"]
        <= 7 * 86400
        for s in stories
    ):
        verdict = "Abstención sobre actualidad: faltan publicaciones de la última semana con una captura vigente."
    elif overlaps:
        verdict = f"{len(overlaps)} pares de publicaciones de grupos distintos cubren temas coincidentes. Su interpretación requiere leer las fuentes."
    elif tagged:
        verdict = "Hay temas identificados. No se halló coincidencia suficiente entre grupos editoriales independientes."
    else:
        verdict = (
            "No se halló un tema de la clasificación en las publicaciones disponibles."
        )
    refs = []
    # Show conflicting or corroborating pairs first, then the freshest story per desk.
    paired = {u for m in overlaps for u in m["urls"]}
    selected = [s for s in stories if s["url"] in paired][:4]
    for s in stories:
        if all(r["family"] != s["family"] for r in selected):
            selected.append(s)
    for s in selected[:8]:
        r = s["row"]
        refs.append(
            reference(
                r["title"],
                r.get("source") or s["family"],
                s["url"],
                r["published"],
                r["published"],
                r.get("received_at"),
                ", ".join(s["topics"]) or "Publicación general.",
                "Comunicado de la institución emisora."
                if s["kind"] == "institucional"
                else "Cobertura editorial; puede citar a otra fuente.",
            )
        )
    return (
        f"{len(stories)} publicaciones verificadas por dominio y fecha. {len(tagged)} con temas identificados.",
        dict(
            count=len(stories),
            sources=desks,
            topics=counts,
            primary_count=primary,
            independent_desks=len(desks),
            deduplicated=len(rows) - len(stories) - discarded,
            excluded_sources=discarded,
            paired_coverage=overlaps[:5],
            contradictions=conflicts,
            matches=[s["url"] for s in tagged],
            latest=stories[0]["row"],
            events=[
                dict(
                    title=s["row"]["title"],
                    url=s["url"],
                    source=s["family"],
                    topics=s["topics"],
                )
                for s in tagged[:5]
            ],
            referencias=refs,
            dictamen=verdict,
        ),
    )
