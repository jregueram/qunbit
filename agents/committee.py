"""Turn scoped agent evidence into a bounded paper order size and traceable vetoes."""

from datetime import datetime, timezone
import math
import time

from agents.catalog import CATALOG


# Related opinions share one budget. Repeating a technical signal cannot add votes.
FAMILIES = {
    "Mercado": ((1, 2, 3, 4, 5, 6, 8, 10, 17, 18, 19, 20, 25), 0.32),
    "Cartera": ((9, 11, 12, 13, 14, 15, 16, 22, 23, 24), 0.32),
    "Validación": ((21, 29, 30, 32, 33, 34, 35), 0.16),
    "Operación": ((26, 27, 28, 31, 36, 37, 38, 39, 40), 0.12),
    "QPU": ((7,), 0.08),
}
CRITICAL = {12, 13, 27, 28}
CORE = {"BTC", "ETH", "USD", "EUR"}


def epoch(v):
    if isinstance(v, (float, int)):
        return float(v)
    if isinstance(v, datetime):
        return v.timestamp()
    t = datetime.fromisoformat(v)
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def unit(v):
    n = float(v)
    if not math.isfinite(n):
        raise ValueError("Indicador no finito")
    return min(1.0, max(0.0, n))


def read_role(i, m, asset, base, venue, buy, now, m_all):
    """Return proportional exposure haircut, an explicit veto, and its explanation."""
    fx = base in {"EUR", "USD"}
    native = asset in CORE

    def risk(n, reason):
        return unit(n), False, reason

    def control(failed, reason):
        return float(failed), bool(failed), reason if failed else "Control superado"

    if i == 1 and asset in m["signals"]:
        signal = m["signals"][asset]
        return risk(
            0
            if signal == ("buy" if buy else "sell")
            else 0.5
            if signal == "hold"
            else 1,
            "Tendencia observada del instrumento",
        )
    if i == 2 and buy:
        net = m.get("network_activity", {}).get(base)
        if (
            net
            and "Desactualizada" not in net["lectura"]
            and 0 <= now - epoch(net["last"]) < 5 * 86400
        ):
            changes = [
                v["change"]
                for v in net.values()
                if isinstance(v, dict) and "change" in v
            ]
            if changes:
                return risk(
                    max(0, -sum(changes) / len(changes)) * 4,
                    "Cambio de actividad en la red del activo",
                )
        if base == "AAPL" and m.get("annual_periods", 0) >= 2:
            return risk(
                max(0, -m["margin_change_pp"]) / 10, "Evolución del margen de Apple"
            )
    if i == 3 and fx and buy and 0 <= now - epoch(m["end"]) < 7 * 86400:
        change = (
            m["eur_chf_change"]
            if base == "EUR"
            else (1 + m["eur_chf_change"]) / (1 + m["eur_usd_change"]) - 1
        )
        return risk(-8 * change, "Variación del cruce frente al franco")
    if i == 4 and buy and m["count"] and m["independent_desks"] >= 2:
        return risk(
            m["contradictions"] / max(1, len(m["events"])),
            "Discordancia entre fuentes de actualidad",
        )
    if i == 5 and buy and m["lexical_coverage"] >= 0.2:
        return risk(
            -m["balance"] * m["lexical_coverage"],
            "Tono adverso ponderado por cobertura editorial",
        )
    if (
        i == 6
        and native
        and base == "EUR"
        and m["evaluated"] >= 30
        and m["empirical_brier"] is not None
        and m["mean_brier"] < m["empirical_brier"]
    ):
        return risk(
            (0.5 - m["probability"]) * (2 if buy else -2),
            "Predicción evaluada contra la frecuencia histórica",
        )
    if i == 7:
        q = m["allocation"]["assets"].get(asset, {})
        if (
            q.get("physical_target_pct") is not None
            and q.get("physical_expires_at", 0) > now
        ):
            return control(
                buy and q["physical_target_pct"] == 0,
                "El dictamen físico vigente fija exposición cero",
            )
    if i == 8 and asset in m["spreads_bps"]:
        return risk(
            m["spreads_bps"][asset] / 75,
            "Diferencial observado en el mercado del activo",
        )
    if i == 9 and base.endswith(("-PERP", "-CFD")) and buy:
        return control(
            m["liquidation"], "El escenario de margen produciría liquidación"
        )
    if i == 10 and fx and buy and m["training_sessions"] >= 30:
        return risk(
            (1 if base == "EUR" else -1) * m["z_score"] / 4,
            "Distancia del cruce EUR/USD a su media",
        )
    if i == 11 and buy:
        return risk(
            m["weights"].get(asset, m["weights"].get("@" + asset, 0)) / 0.25,
            "Exposición acumulada al instrumento",
        )
    if i == 12:
        return control(m["reconciled"] is not True, "Saldos y patrimonio no concilian")
    if i == 13:
        return control(m["veto"], "El director de riesgos bloquea la orden")
    if i == 14 and m["receipt_count"] > 0:
        return risk(
            sum(
                m["statuses"].get(k, 0)
                for k in ("failed", "rejected", "partially_filled")
            )
            / m["receipt_count"],
            "Incidencias en ejecuciones recientes",
        )
    if i == 15 and buy and m["receipt_count"]:
        equity = m_all.get(11, {}).get("equity_chf", 0)
        if equity > 0:
            year = str(datetime.fromtimestamp(now, timezone.utc).year)
            return risk(
                max(0, m["turnover_chf"].get(year, 0) / equity - 1) / 5,
                "Rotación registrada respecto al patrimonio",
            )
    if i == 16 and buy and m.get("reference")=="USD":
        total=m["total_usd"]
        return risk(max(0,.1-m["parts_usd"].get("USD_cash",0)/total)*10 if total>0 else 1,"Reserva de liquidez USD")
    if i == 16 and buy and m["total_chf"] > 0:
        return risk(
            max(0, 0.1 - m["parts_chf"]["CHF"] / m["total_chf"]) * 10,
            "Reserva de liquidez en francos",
        )
    if i == 17 and base == m["asset"] and buy:
        costs = m["unit_cost_chf"]
        v = next((x for x in costs if x.lower().startswith(venue)), None)
        if len(costs) > 1 and v and min(costs.values()) > 0:
            return risk(
                (costs[v] / min(costs.values()) - 1) * 100,
                "Sobrecoste de la ruta frente a otra oferta del activo",
            )
    if (
        i == 18
        and base == "BTC"
        and m["route_count"] >= 2
        and m.get("positive")
        and buy
    ):
        return risk(
            float(not m["from_venue"].lower().startswith(venue)),
            "Ruta de entrada comparada entre plazas",
        )
    if i == 19 and fx and buy and m["vol_baseline"] > 0:
        return risk(
            m["vol_recent"] / m["vol_baseline"] - 1,
            "Aumento de volatilidad del cruce de referencia",
        )
    if i == 20 and fx and buy:
        weights = m_all.get(11, {}).get("weights", {})
        return risk(
            m["pearson"] * weights.get("USD" if base == "EUR" else "EUR", 0) * 4,
            "Correlación con la otra divisa de la cartera",
        )
    if i == 21 and base == "EUR" and buy:
        return risk(
            -m["validation_score"] * 10,
            "Pérdida observada en la selección histórica EUR",
        )
    if i == 22 and buy:
        suffix="usd" if m.get("reference")=="USD" else "chf"
        change=m["change_"+suffix];equity=m["after_"+suffix]-change
        return risk(-change/equity*5 if equity>0 else 1,"Pérdida relativa en el escenario de crisis")
    if i == 23 and buy and m["mid_value_chf"] > 0:
        return risk(
            1 if not m["complete"] else 10 * (1 - m["valued_chf"] / m["mid_value_chf"]),
            "Cobertura y coste estimado de liquidación",
        )
    if i == 24 and buy:
        return control(m["cash_cents"] <= 0, "Sin efectivo disponible")
    if i == 25 and asset in m["min_edge_required_bps"]:
        return risk(
            max(0, m["min_edge_required_bps"][asset] - 30) / 75,
            "Coste de ida y vuelta por encima del coste base",
        )
    if i == 26 and (
        native or asset in m["crossed"] or asset in m["older_than_60s_or_future"]
    ):
        return control(
            asset in m["crossed"] or asset in m["older_than_60s_or_future"],
            "Libro cruzado, antiguo o futuro",
        )
    if i == 27:
        return control(
            bool(m["issues"]) or m["mode"] != "paper",
            "Incidencia en la política de ejecución paper",
        )
    if i == 28:
        return control(
            m["quick_check"] != "ok" or m["disk_free_gib"] <= 0.05,
            "Almacenamiento insuficiente o base de datos dañada",
        )
    if i == 29 and base == "EUR" and buy:
        return risk(
            max(0, m["prior_hit_rate"] - m["recent_hit_rate"]) * 3,
            "Deterioro del acierto histórico para EUR",
        )
    if (
        i == 30
        and base == "EUR"
        and m["scored"] >= 30
        and m["empirical_brier"] is not None
    ):
        return risk(
            (m["mean_brier"] - m["empirical_brier"]) * 5,
            "Error frente a la referencia causal",
        )
    if i == 31:
        return risk(
            m["cycles"] > 1 and m["review_rows"] == 0,
            "Continuidad del historial de evaluaciones",
        )
    if i == 32 and base == "EUR" and buy:
        return risk(
            1 - min(1, m["version"] / 30), "Número de etiquetas reales aprendidas"
        )
    if i == 33 and base == "EUR" and buy and m["states"] and m["holdout_return"] > 0:
        return risk(
            -m["mean_long_advantage"] * 10,
            "Ventaja larga de la política con rendimiento reservado positivo",
        )
    if i == 34 and base == "EUR" and buy:
        return risk(
            max(m["hold_return"], m["cash_return"]) - m["candidate_return"],
            "Desventaja frente a referencias en el tramo reservado",
        )
    if i == 35 and base == "EUR":
        return risk(
            float(m["regime"] == ("down" if buy else "up")),
            "Régimen diario estimado para EUR/CHF",
        )
    if i == 36 and m["over_budget"] is not None:
        return risk(
            m["over_budget"], "Duración del último ciclo frente a su presupuesto"
        )
    if i == 37:
        counts = m["status_counts"]
        return risk(
            counts.get("failed", 0) / max(1, sum(counts.values())),
            "Fallos entre trabajos de investigación",
        )
    if i == 38:
        return risk(
            bool(m["budget_excess_jobs"]),
            "Trabajos que exceden el presupuesto de coste cero",
        )
    if i == 39:
        return risk(not m["matched"], "Coincidencia entre la memoria y su réplica")
    if i == 40:
        return risk(not m["verified"], "Resultado del último ensayo de restauración")
    return None


# Review cycles and source facts have distinct lifetimes. Horizons are policy
# assumptions for sizing; the data ages and coefficients are returned to clients.
DAY = 86400
FACT_HORIZONS = {
    2: 450*DAY, 3: 7*DAY, 4: 2*DAY, 5: 2*DAY, 6: 7*DAY, 7: DAY,
    10: 7*DAY, 14: 30*DAY, 15: 366*DAY, 19: 7*DAY, 20: 7*DAY,
    21: 120*DAY, 29: 7*DAY, 30: 7*DAY, 32: 7*DAY, 33: 120*DAY,
    34: 120*DAY, 35: 7*DAY,
}
ASSET_SCOPED = {1,2,3,6,7,8,9,10,11,17,18,19,20,21,25,26,29,30,32,33,34,35}


def evidence_weight(role, review, metrics, base, now):
    """Policy coefficients describe provenance and timing, not predictive accuracy."""
    age = now-epoch(review["at"])
    data_at = review.get("data_at")
    horizon = FACT_HORIZONS.get(role, 120)
    if role == 2 and base in metrics.get("network_activity", {}):
        data_at = metrics["network_activity"][base].get("last")
        horizon = 5*DAY
    if role == 3:
        data_at = metrics.get("end",data_at)
    # Operational checks run synchronously while constructing this very
    # report. Their exact receipt time is recorded separately from the opening
    # market snapshot and may follow it. Never grant this clock to market data.
    synchronous = (role in {27,28,31,36,37,39,40} and review.get("kind") == "diagnóstico"
                   and data_at is not None and review.get("evaluated_at") is not None
                   and epoch(data_at) == epoch(review["evaluated_at"]))
    data_age = age if synchronous else None if data_at is None else now-epoch(data_at)
    if data_age is not None and not 0 <= data_age < horizon:
        return 0.,0.,0.,"Fecha de la evidencia futura o caducada."
    has_provenance = bool(review.get("source")) and review.get("source")!="Sin evidencia disponible"
    quality = (1. if has_provenance else .5) * (1. if data_age is not None else .5)
    reasons = ["Fuente identificada" if has_provenance else "Fuente sin identificar",
               "dato fechado" if data_age is not None else "fecha del dato sin acreditar"]
    if synchronous:
        reasons.append("medición local del propio informe")
    if review.get("kind") == "histórico":
        quality *= .5
        reasons.append("copia histórica")
    if "actualización fallida" in review.get("quality","").casefold():
        quality *= .5
        reasons.append("última actualización fallida")
    freshness = max(.01, 1-age/120)
    if data_age is not None:
        freshness *= 1-data_age/horizon
    applicability = 1. if role in ASSET_SCOPED else .75
    reasons.append("criterio del instrumento" if role in ASSET_SCOPED else "criterio transversal")
    return quality,freshness,applicability,", ".join(reasons)+"."


def normalize_weights(rows):
    """Equal family priors per applicable role, then deterministic largest remainders."""
    masses = {}
    for family, (_, budget) in FAMILIES.items():
        active = [r for r in rows if r["family"]==family and r["quality"]*r["freshness"]*r["applicability"]>0]
        for r in active:
            masses[r["id"]] = budget*r["quality"]*r["freshness"]*r["applicability"]/len(active)
    total = sum(masses.values())
    # Reserve one representable basis point per eligible role. Rounding must
    # never silently turn genuine but weak evidence into an abstention.
    shares = {i:1+(10000-len(masses))*mass/total for i,mass in masses.items()}
    allocated = {i:math.floor(v) for i,v in shares.items()}
    remaining = 10000-sum(allocated.values())
    for i in sorted(shares,key=lambda i:(-(shares[i]-allocated[i]),i))[:remaining]:
        allocated[i]+=1
    for r in rows:
        bp=allocated.get(r["id"],0)
        r.update(weight_bps=bp,weight_pct=bp/100,weight=bp/10000)


def assess(reviews, asset, side, *, now=None, base=None, venue=None):
    now = time.time() if now is None else epoch(now)
    buy = side == "buy"
    base = base or asset
    venue = (venue or (asset.split(":")[0] if ":" in asset else "kraken")).lower()
    rows = (
        {int(i): r for i, r in reviews.items()}
        if isinstance(reviews, dict)
        else {int(r["id"]): r for r in reviews}
    )
    rows = {i: r for i, r in rows.items() if isinstance(r, dict)}
    inputs = {}
    for i, r in rows.items():
        try:
            if r.get("status") == "funcional" and 0 <= now - epoch(r["at"]) <= 120:
                inputs[i] = r["metrics"]
        except KeyError, ValueError, TypeError, OverflowError:
            continue
    contributors = []
    for family, (roles, budget) in FAMILIES.items():
        group = []
        for i in roles:
            opinion = None
            if i in inputs:
                try:
                    opinion = read_role(
                        i, inputs[i], asset, base, venue, buy, now, inputs
                    )
                except KeyError, TypeError, ValueError, ArithmeticError, OverflowError:
                    pass
            source = rows.get(i, {})
            quality=freshness=applicability=0.
            weight_reason="Sin evidencia vigente aplicable a esta orden."
            if opinion is not None:
                try:
                    quality,freshness,applicability,weight_reason=evidence_weight(i,source,inputs[i],base,now)
                except (KeyError,TypeError,ValueError,OverflowError,OSError):
                    weight_reason="Fecha o metadatos de evidencia inválidos."
                if not freshness and not (i!=7 and opinion[1]):
                    opinion=None
            if opinion is None and i in CRITICAL:
                opinion = (
                    1.0,
                    True,
                    "Falta una evaluación vigente del control obligatorio",
                )
            effect, veto, reason = opinion or (
                0.0,
                False,
                "Sin evidencia vigente aplicable a esta orden",
            )
            group.append(
                dict(
                    id=i,
                    name=CATALOG[i - 1][0],
                    family=family,
                    applied=opinion is not None,
                    quality=quality,freshness=freshness,applicability=applicability,weight_reason=weight_reason,
                    weight=0.0,
                    effect=effect,
                    veto=veto,
                    reason=reason,
                    at=source.get("at"),
                    data_at=source.get("data_at"),
                    evaluated_at=source.get("evaluated_at"),
                    source=source.get("source", "")[:300],
                )
            )
        contributors.extend(group)
    normalize_weights(contributors)
    veto = any(r["veto"] for r in contributors)
    factor = (
        0.0
        if veto
        else round(
            max(0.0, 1 - sum(r["weight"] * r["effect"] for r in contributors)), 6
        )
    )
    return dict(
        weight_total_bps=sum(r["weight_bps"] for r in contributors),
        unallocated_bps=10000-sum(r["weight_bps"] for r in contributors),
        asset=asset,
        side=side,
        factor=factor,
        veto=veto,
        applied=sum(r["applied"] for r in contributors),
        contributors=sorted(contributors, key=lambda r: r["id"]),
    )


def without_stale_hardware(verdict):
    """Discard a prior physical input if its exact market/bar fingerprint moved."""
    votes = verdict.get("contributors", ())
    if not any(r.get("id") == 7 and r.get("applied") for r in votes):
        return verdict
    votes = [
        {
            **r,
            "applied": False,
            "quality":0., "freshness":0., "applicability":0.,
            "weight_bps":0, "weight_pct":0., "weight_reason":"Dictamen físico caducado o huella distinta.",
            "weight": 0.0,
            "effect": 0.0,
            "veto": False,
            "reason": "Cambió la huella de las velas o caducó el dictamen físico.",
        }
        if r.get("id") == 7
        else dict(r)
        for r in votes
    ]
    if all({"family","quality","freshness","applicability"} <= r.keys() for r in votes):
        normalize_weights(votes)
    assigned=sum(r.get("weight_bps",round(r["weight"]*10000)) for r in votes)
    blocked = any(r.get("veto") for r in votes)
    factor = (
        0.0
        if blocked
        else round(max(0.0, 1 - sum(r["weight"] * r["effect"] for r in votes)), 6)
    )
    return {
        **verdict,
        "contributors": votes,
        "weight_total_bps":assigned, "unallocated_bps":10000-assigned,
        "veto": blocked,
        "factor": factor,
        "applied": sum(bool(r.get("applied")) for r in votes),
    }
