"""Inputs to the 40 local agents. Remote facts are immutable, dated research snapshots."""

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone, date
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import time
from learning.lab import snapshot
from learning.league import league
from engines.inference.gguf_cli import EXE, MODEL

ARCHIVE = Path(__file__).with_name("public_archive.json")
ARCHIVE_DIGEST = "35b2b3109f38d32b1d363dc491a73def5a57368314ec478cdb81689974d61368"


@dataclass(frozen=True)
class Evidence:
    data: object
    kind: str
    source: str
    observed_at: str | None = None
    quality: str | None = None


def stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise ValueError("Fecha sin huso")
    return dt.astimezone(timezone.utc).isoformat()


@lru_cache(maxsize=1)
def archive():
    raw = ARCHIVE.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != ARCHIVE_DIGEST:
        raise ValueError("Integridad de fuentes públicas")
    return json.loads(raw)


@lru_cache(maxsize=1)
def baseline():
    return league(snapshot())


def local_ops(db, path, state):
    stats = db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
    cycles = db.execute("SELECT COUNT(*) FROM cycles").fetchone()[0]
    page_count = db.execute("PRAGMA page_count").fetchone()[0]
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    size = page_count * page_size
    # Integrity check of persisted records, bounded by retention.
    check = db.execute("PRAGMA quick_check(1)").fetchone()[0]
    local = "SQLite del registro y métricas del proceso de Qunbit"
    ev = lambda value: Evidence(value, "diagnóstico", local)
    jobs = []
    job_path = path.parent / "jobs" / "research.sqlite3"
    if job_path.is_file():
        with closing(
            sqlite3.connect(job_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as job_db:
            job_db.row_factory = sqlite3.Row
            query = "SELECT id,status,available,expires FROM jobs WHERE status IN ('queued','running') ORDER BY expires LIMIT 128"
            jobs = [
                dict(row, now=time.time(), budget_chf=0)
                for row in job_db.execute(query)
            ]
    return {
        "health": ev(
            {
                "quick_check": check,
                "bytes": size,
                "free": shutil.disk_usage(path.parent).free,
            }
        ),
        "storage": ev({"reviews": stats, "cycles": cycles, "bytes": size}),
        "performance": ev(
            {
                "cores": os.process_cpu_count() or 1,
                "last_cycle_ms": state.get("last_cycle_ms"),
                "budget_ms": 2000,
            }
        ),
        "policy": ev(
            {
                "mode": state.get("mode"),
                "live_authority": bool(state.get("live_execution_enabled", False)),
                "secrets_in_sandbox": any(
                    k in os.environ
                    for k in ("KRAKEN_API_SECRET", "IBKR_PASSWORD", "WALLET_MNEMONIC")
                ),
            }
        ),
        "queue": Evidence(
            jobs,
            "diagnóstico",
            "Trabajos locales pendientes en jobs/research.sqlite3 o cola todavía vacía; no hay nodos cloud",
        ),
    }


def document_inputs(at, refresh=None):
    installed = os.getenv("INVEST_LOCAL_GGUF") or (
        str(MODEL) if MODEL.is_file() and EXE.is_file() else None
    )
    docs = archive()
    recorded = docs["retrieved"]
    cutoff = stamp(at)
    ev = {
        "financial": Evidence(
            docs["financial"],
            "histórico",
            f"SEC, Apple 10-K {docs['financial']['accession']} (USD); no se usa para la señal",
        ),
        "news": Evidence(
            [n for n in docs["news"] if stamp(n["published"]) <= cutoff],
            "histórico",
            f"Archivo RSS BCE capturado {recorded}; títulos en inglés",
        ),
        "league": Evidence(
            baseline(),
            "histórico",
            "Q-learning tabular entrenado localmente en 511 sesiones BCE 2024–2025; resultados OOS",
        ),
    }
    # The archive has no intra-day publication history. Keep it out of retrospective decisions.
    if cutoff < stamp(recorded):
        ev.pop("news", None)
    if cutoff[:10] < docs["financial"]["filed"]:
        ev.pop("financial", None)
    usd = dict(docs["usd_per_eur"])
    rows = [(d, e, usd[d]) for d, e in snapshot() if d < cutoff[:10] and d in usd]
    if len(rows) >= 83:
        ev["fx"] = Evidence(
            {"rows": rows, "local_model": installed},
            "histórico",
            f"Referencias diarias BCE EUR/CHF y EUR/USD hasta {rows[-1][0]}; estudio fuera de ejecución",
        )
    if len(rows) < 511:
        ev.pop("league", None)
    if refresh:
        for kind, record in refresh.items():
            received = datetime.fromtimestamp(
                record["timestamp"], timezone.utc
            ).isoformat()
            if received > cutoff:
                continue
            payload = record["data"]
            if kind == "financial" and payload["filed"] <= cutoff[:10]:
                ev[kind] = Evidence(
                    payload,
                    "fundamental",
                    f"SEC, Apple 10-K {payload['accession']}; capturado {received}",
                )
            if kind == "news":
                from agents.sources import news_view

                view = news_view(record, datetime.fromisoformat(cutoff).timestamp())
                if view["status"] in ("fresh", "stale"):
                    ev[kind] = Evidence(
                        [
                            dict(
                                title=n["title"],
                                url=n["url"],
                                published=n["published_at"],
                            )
                            for n in view["items"]
                        ],
                        "prensa pública" if view["fresh"] else "prensa caducada",
                        f"BCE RSS; captura {received}; antigüedad {view['age_s']} s",
                    )
            if kind == "fx":
                span = [r for r in payload if r[0] < cutoff[:10]]
                if len(span) >= 83:
                    ev[kind] = Evidence(
                        {"rows": span, "local_model": installed},
                        "referencias publicadas",
                        f"BCE EUR/CHF y EUR/USD hasta {span[-1][0]}; capturado {received}",
                    )
    # Combine the news desks for research. The execution gate remains exclusively
    # the independently refreshed central-bank bulletin.
    from agents import editorial
    from agents.sources import ECB, news_view

    moment = datetime.fromisoformat(cutoff).timestamp()
    from agents.economic_news import economic_panel
    view = economic_panel(refresh or {}, moment)
    business_status = view["editorial"]["status"]
    world = {"editorial": view["mundo"]}
    ev.pop("news", None)
    states = {"fresh": "actualizado", "stale": "captura caducada", "archive": "archivo histórico",
              "unavailable": "sin captura disponible"}
    publications = {item["url"]: dict(title=item["title"], url=item["url"],
                    published=item["published_at"], source=item["source"],
                    language=item.get("language","en"),
                    received_at=item.get("received_at") or view.get("archived_at"),
                    fresh=(item.get("received_at") is not None and
                           0 <= moment - datetime.fromisoformat(item["received_at"]).timestamp() < 3600),
                    summary=item.get("summary", ""))
                    for item in view["items"]}
    from agents.research import official_record
    if "financial" in ev:
        entry=ev["financial"]
        periods, capture=official_record(refresh,"fundamentals",cutoff)
        networks, network_capture=official_record(refresh,"network_activity",cutoff)
        if isinstance(periods,dict):periods=periods.get("rows",[])
        latest=max([entry.data]+[r for r in periods if r["filed"]<=cutoff[:10]],key=lambda r:(r["period_end"],r["filed"]))
        ev["financial"]=replace(entry,data=dict(latest,comparators=periods,cutoff=cutoff,networks=networks,
            financial_capture=capture or (datetime.fromtimestamp(refresh["financial"]["timestamp"],timezone.utc).isoformat() if refresh and "financial" in refresh and refresh["financial"]["timestamp"]<=moment else recorded),
            network_capture=network_capture))
    if "fx" in ev:
        entry=ev["fx"]
        policy,capture=official_record(refresh,"official_macro",cutoff)
        ev["fx"]=replace(entry,data=dict(entry.data,policy=policy,policy_capture=capture,cutoff=cutoff,
            fx_capture=datetime.fromtimestamp(refresh["fx"]["timestamp"],timezone.utc).isoformat()
                if refresh and "fx" in refresh and refresh["fx"]["timestamp"]<=moment else recorded))
    if publications:
        rows = list(publications.values())
        sources = list(dict.fromkeys(r["source"] for r in rows))
        ev["news"] = Evidence(rows, "prensa pública" if any(r["fresh"] for r in rows) else "histórico", " · ".join(sources),
            max(r["published"] for r in rows), f"{ECB}: {states[view['status']]}. "
            f"{editorial.SOURCE}: {states[business_status]}. BBC Mundo: {states[world['editorial']['status']]}.")
    return ev


def financial_inputs(state, at, refresh=None):
    try:
        at = min(stamp(at), stamp(state["asof"])) if state.get("asof") else at
        ev = document_inputs(at, refresh)
    except OSError, ValueError, TypeError, KeyError:
        # A corrupt or missing research archive cannot disable the independent controls.
        ev = {}
    native=state.get("native_portfolio")
    if native is not None and state.get("reference")=="USD":
        # Old FX training and venue observations remain historical; do not
        # reinterpret them as native portfolio evidence.
        for key in ("fx","venues","league","model"):
            ev.pop(key,None)
        if native.get("valuation_fresh") and native.get("equity_usd") is not None:
            parts=[{"asset":"USD_cash","value_usd":float(native["cash_usd_mark"])}]
            parts.extend({"asset":p["market"],"value_usd":float(p["value_usd"])} for p in native["positions"])
            account=dict(reference="USD",mode=state["mode"],cash_usd=float(native["cash_usd_mark"]),
                         equity_usd=float(native["equity_usd"]),balances=parts,halted=state.get("halted",False),
                         reconciliation_required=state.get("reconciliation_required",False))
            ev["account"]=Evidence(account,"simulacion","Native paper ledger USD: "+str(native["epoch_sha256"]))
    elif "cash_chf" in state and "equity_chf" in state:
        account = {
            k: state.get(k)
            for k in (
                "cash_chf",
                "equity_chf",
                "mode",
                "halted",
                "reconciliation_required",
            )
        }
        balances = state.get("balances")
        if balances is None:
            cash = account["cash_chf"]
            balances = [
                {"asset": "CHF", "quantity": cash, "price_chf": 1.0, "value_chf": cash}
            ]
            balances.extend(
                {
                    "asset": p["symbol"],
                    "quantity": p["quantity"],
                    "price_chf": p["mark_chf"],
                    "value_chf": p["market_value_chf"],
                }
                for p in state.get("positions", [])
            )
        account["balances"] = balances
        ev["account"] = Evidence(
            account,
            "simulación",
            f"Libro paper del ciclo {state.get('cycle', 'local')} en CHF",
        )
    if "orders" in state and native is None:
        out = []
        for order in state["orders"]:
            fill = order.get("fill") or {}
            gross = order.get(
                "gross_chf", fill.get("quantity", 0) * fill.get("price_cents", 0) / 100
            )
            out.append(
                {
                    "status": order.get("status", "filled"),
                    "gross_chf": float(gross),
                    "fee_chf": float(
                        order.get("fee_chf", order.get("commission_chf", 0))
                    ),
                    "at": order.get("at", ""),
                }
            )
        ev["orders"] = Evidence(
            out,
            "simulación",
            "Ventana de recibos entregada por el motor paper, importes CHF",
        )
    source = str(state.get("source", "no identificada"))
    if "closed_bars" in state and state.get("asof"):
        bar_source = state["history_source"]
        ev["quantum_bars"] = Evidence(
            dict(bars=state["closed_bars"], asof=state["asof"], source=bar_source,
                 model_version=state.get("quantum_model_version", 2)),
            "cierres observados", bar_source,
        )
    if state.get("history"):
        series = {
            asset: [float(x) for x in values[-120:]]
            for asset, values in state["history"].items()
            if values
        }
        if series and all(
            all(math.isfinite(x) and x > 0 for x in vals) for vals in series.values()
        ):
            ev["market"] = Evidence(
                {"history": series},
                "mercado" if "kraken" in source.lower() else "simulación",
                " · ".join(dict.fromkeys((state.get("history_source", source), source))),
                state.get("asof", at),
            )
    if state.get("books"):
        b = {
            a: {
                **q,
                "bid": float(q["bid"]),
                "ask": float(q["ask"]),
                "age_s": float(q["age_s"]),
            }
            for a, q in state["books"].items()
            if q.get("bid") is not None
            and q.get("ask") is not None
            and q.get("age_s") is not None
        }
        if b:
            ev["books"] = Evidence(
                b,
                "mercado" if "kraken" in source.lower() else "simulación",
                source + " · libros del ciclo",
            )
            from agents import venues
            routes = venues.observed(b, source, (refresh or {}).get("venue_book"), state.get("asof") or at) if native is None else []
            if routes:
                ev["venues"] = Evidence(routes, "mercado" if "kraken" in source.lower() else "prueba",
                    " · ".join(q["venue"] for q in routes), state.get("asof"),
                    f"{len(routes)} rutas observadas. Comisión paper supuesta de 10 pb por tramo. "
                    "Para el cruce entre sedes se exige un desfase máximo de 15 s.")
    return ev


def annotate(data, state, at, failures):
    """Keep distinct the date of the underlying fact and the date of this review."""
    out = {}
    for key, entry in data.items():
        fact = entry.observed_at
        quality = entry.quality
        raw = entry.data
        failed_keys = ["news","editorial","mundo"] if key == "news" else ["venue_book" if key == "venues" else key]
        if key == "fx":
            fact = raw["rows"][-1][0]
            days = (datetime.fromisoformat(at).date()-date.fromisoformat(fact)).days
            quality = f"Última referencia oficial de hace {days} días." if days >= 0 else "Referencia fechada."
            if days > 5:
                quality += " Serie histórica, sin referencia diaria reciente."
        elif key == "financial":
            fact = raw["filed"]
            quality = f"Informe anual de {raw['issuer']}, ejercicio cerrado el {raw['period_end']}. Presentado el {fact}."
        elif key == "league":
            fact = raw["holdout"][-1]
            quality = f"Ensayo histórico. Tramo reservado del {raw['holdout'][0]} al {fact}."
        elif key == "orders":
            fact = max((x["at"] for x in raw if x.get("at")), default=None)
            quality = f"Ventana de {len(raw)} recibos paper." if raw else "El motor todavía no entregó recibos en esta ventana."
        elif key == "books":
            times = [q[k] for q in raw.values() for k in ("bid_at","ask_at") if q.get(k)]
            fact = min(times, default=None)
            aged = [a for a,q in raw.items() if not 0 <= q["age_s"] <= 60]
            quality = "Cotizaciones caducadas o futuras: " + ", ".join(aged) if aged else "Libros observados dentro de 60 segundos en el ciclo."
        elif key == "account":
            fact = state.get("asof")
            quality = "Valoración de la cartera paper al ciclo indicado."
        elif key == "model":
            fact = raw["asof"]
            quality = f"Modelo local EUR/CHF. {raw['updates']} etiquetas evaluadas."
        elif key == "quantum_bars":
            ends = [bar[-1][0] for bar in raw["bars"].values() if bar]
            fact = datetime.fromtimestamp(min(ends), timezone.utc).isoformat() if ends else None
            quality = "Cierres de cinco minutos observados antes del cálculo."
        elif key == "venues":
            fact = state.get("asof")
            quality = entry.quality or entry.source
        elif key == "market":
            quality = "Serie de precios disponible en el ciclo. " + (f"Intervalo de cierre: {state['history_interval_s']} s." if state.get("history_interval_s") else entry.kind)
        elif key in ("health","replica","recovery","storage","performance","policy","queue"):
            fact = at
            quality = "Medición local del servidor durante esta evaluación."
        if entry.kind == "histórico" and key in ("fx","financial"):
            quality = "Copia histórica del archivo. " + quality
        if key == "financial": failed_keys += ["fundamentals","network_activity"]
        if key == "fx": failed_keys += ["official_macro"]
        if key == "news": failed_keys += ["policy_news"]
        errors = [failures[k]["label"] for k in failed_keys if k in failures]
        if errors:
            quality = (quality or entry.kind) + " Última actualización fallida: " + ", ".join(errors) + "."
        out[key] = replace(entry, observed_at=fact, quality=quality)
    return out


def model_evidence(db, state, learn):
    if state.get("reference")=="USD":return None # never update legacy EUR/CHF model with a native quote
    hist = state.get("history", {}).get("EUR", [])
    q = state.get("books", {}).get("EUR", {})
    t = max((q[k] for k in ("bid_at","ask_at") if q.get(k)), default=state.get("asof"))
    if not hist or not t:
        return None
    when = stamp(t)
    if q and (not 0 <= q.get("age_s", 0) <= 60 or state.get("asof") and when > stamp(state["asof"])):
        return None
    price = float(hist[-1])
    if not math.isfinite(price) or price <= 0:
        return None
    # Version 1 trained a down label on unchanged prices. Keep it intact for
    # historical reports and fit a separate model only on distinct observations.
    row = db.execute("SELECT payload FROM online_model WHERE id=2").fetchone()
    model = json.loads(row[0]) if row else None
    if model and when < model["asof"]:
        return None
    if model and (when == model["asof"] or price == model["price"]):
        return model
    if model is None:
        model = {
            "updates": 0,
            "bias": 0.0,
            "weight": 0.0,
            "last_label": None,
            "squared_error": 0.0,
            "feature": 0.0,
            "probability": 0.5,
            "baseline_probability": .5, "baseline_squared_error":0.0, "positive_labels":0,
            "comparable_labels":0,
        }
    else:
        delta = price / model["price"] - 1
        if learn:
            label = int(delta > 0)
            residual = label - model["probability"]
            model["squared_error"] += residual**2
            if "baseline_probability" in model:
                model["baseline_squared_error"] += (label-model["baseline_probability"])**2
                model["comparable_labels"] += 1
                model["positive_labels"] += label
            else:
                model.update(baseline_squared_error=0,comparable_labels=0,positive_labels=0)
            model["bias"] += 0.05 * residual
            model["weight"] += 0.05 * residual * model["feature"]
            model["updates"] += 1
            model["last_label"] = label
        model["feature"] = max(-3.0, min(3.0, delta * 100))
    model["probability"] = 1 / (
        1
        + math.exp(
            -max(-40, min(40, model["bias"] + model["weight"] * model["feature"]))
        )
    )
    model.update(asof=when, price=price)
    model["baseline_probability"]=(model.get("positive_labels",0)+1)/(model.get("comparable_labels",0)+2)
    db.execute("INSERT OR REPLACE INTO online_model VALUES(2,?)", (json.dumps(model),))
    return model
