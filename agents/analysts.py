"""Forty scoped research and control functions. Each consumes only its declared inputs."""

from collections import Counter
import math
import re
from statistics import mean, pstdev, correlation, median
from functools import lru_cache
from digital_twin.margin import microcapital

FUNCTIONS = {}


def analyst(role, *inputs):
    def register(func):
        FUNCTIONS[role] = (inputs, func)
        return func

    return register


def need(condition, message="Muestra insuficiente"):
    if not condition:
        raise ValueError(message)


def result(summary, **metrics):
    return summary, metrics


def returns(prices):
    return [b / a - 1 for a, b in zip(prices, prices[1:])]


@analyst(1, "market")
def technical(m):
    signals = {}
    change = {}
    for asset, prices in m["history"].items():
        if not prices:
            continue
        r = prices[-1] / prices[max(0, len(prices) - 6)] - 1
        change[asset] = r
        signals[asset] = (
            "hold"
            if len(prices) < 2 or abs(r) < 0.00015
            else ("buy" if r > 0 else "sell")
        )
    need(signals, "Sin precios observados")
    return result(
        f"Momentum de hasta 5 intervalos en {len(signals)} activos",
        signals=signals,
        change=change,
        threshold=0.00015,
    )


@analyst(2, "financial")
def fundamental(f):
    from agents import research
    return research.financial(f)


@analyst(3, "fx")
def macro(f):
    from agents import research
    return research.macro(f)


@analyst(4, "news")
def news(n):
    need(n, "Sin publicaciones fechadas")
    rows = sorted(n, key=lambda x: x["published"], reverse=True)
    from agents import research
    return research.news_evidence(rows)


@analyst(5, "news")
def sentiment(n):
    need(n, "Sin titulares fechados")
    tokens = [re.findall(r"[^\W\d_]+", item["title"].casefold()) for item in n]
    words = Counter(w for row in tokens for w in row)
    favorable = set("growth progress strong resilience recovery improved strengthening crecimiento fortaleza recuperación mejora avance".split())
    adverse = set("risk risks weak crisis loss uncertain uncertainty stress decline riesgo riesgos debilidad caída pérdidas incertidumbre tensión".split())
    positive = sum(words[w] for w in favorable)
    negative = sum(words[w] for w in adverse)
    total = positive + negative
    return result(
        f"Tono léxico: {positive} términos favorables y {negative} adversos",
        balance=(positive - negative) / total if total else None,
        positive=positive,
        negative=negative,
        headlines=len(n),
        lexical_coverage=sum(bool(set(row) & (favorable | adverse)) for row in tokens) / len(tokens),
    )


@analyst(6, "model")
def predict(m):
    n=m["updates"]
    paired=m.get("comparable_labels",0)
    baseline=m.get("baseline_squared_error",0)/paired if paired and paired==n else None
    brier=m["squared_error"]/n if n else None
    verdict=("Calentamiento: todavía no se han resuelto 30 predicciones distintas." if n<30 else
             "Muestra aún sin referencia empírica comparable." if baseline is None else
             "El error observado es menor que el de la frecuencia histórica disponible antes de cada predicción." if brier<baseline else
             "El error observado iguala o supera al de la frecuencia histórica disponible antes de cada predicción.")
    return result(
        f"EUR/CHF: estimación del modelo para la próxima subida {m['probability']:.1%}. {n} resultados vencidos.",
        probability=m["probability"],
        horizon="siguiente observación distinta",
        updates=m["updates"],
        asof=m["asof"],
        mean_brier=brier, empirical_brier=baseline, evaluated=n,
        dictamen=verdict+" Esta estimación no acredita calibración.",
    )


@analyst(7, "fx")
def quantum(f):
    rows = f["rows"][-32:]
    # Two positions (EUR and USD), one selected. Risk and reward use the same observations.
    eur = returns([r[1] for r in rows])
    usd = returns([r[1] / r[2] for r in rows])
    costs = [5 * (pstdev(x) - mean(x)) for x in (eur, usd)]
    energies = [1.0, costs[0], costs[1], 1 + sum(costs)]
    # Calculate a two-qubit p=1 circuit and choose its lowest expected energy.
    from engines.quantum.tournament import probabilities

    best = None
    for gamma in (0.3, 1, 2.1, 3.8):
        for beta in (0.15, 0.45, 0.8, 1.2):
            probs = probabilities(energies, 2, gamma, beta)
            expectation = sum(p * e for p, e in zip(probs, energies))
            if best is None or expectation < best[0]:
                best = expectation, probs
    exact = min((1, 2), key=energies.__getitem__)
    mode = max((1, 2), key=best[1].__getitem__)
    return result(
        f"QAOA de 2 cúbits: probabilidad {best[1][exact]:.1%} del mínimo clásico",
        exact_asset=["EUR", "USD"][exact - 1],
        qaoa_asset=["EUR", "USD"][mode - 1],
        p_optimal=best[1][exact],
        expected_energy=best[0],
        observations=len(rows),
    )


@analyst(8, "books")
def hft(books):
    ages = [float(b["age_s"]) for b in books.values()]
    spread = {
        a: 10000 * (b["ask"] - b["bid"]) / ((b["ask"] + b["bid"]) / 2)
        for a, b in books.items()
    }
    return result(
        f"Peor antigüedad de libro {max(ages):.2f} s",
        max_age_s=max(ages),
        median_age_s=median(ages),
        spreads_bps=spread,
    )


@analyst(9, "account")
def derivative(a):
    if a.get("reference")=="USD":
        notional=a["cash_usd"]*3;eq=a["cash_usd"]-.20*notional;maintenance=.10*notional*.8
        return result(f"Escenario lineal tras choque: {eq:.2f} USD",reference="USD",notional_usd=notional,
                      post_gap_equity_usd=eq,post_gap_maintenance_usd=maintenance,liquidation=eq<=maintenance)
    collateral = a["cash_chf"]
    # One hypothetical linear contract, 3x long. Gap loss measured before exit costs.
    notional = collateral * 3
    equity = collateral - 0.20 * notional
    maintenance = 0.10 * notional * 0.8
    return result(
        f"Escenario lineal 3×: valor tras un hueco de −20% {equity:.2f} CHF",
        notional_chf=notional,
        post_gap_equity_chf=equity,
        post_gap_maintenance_chf=maintenance,
        liquidation=equity <= maintenance,
    )


@analyst(10, "fx")
def pairs(f):
    rows = f["rows"][-61:]
    # Ratio of the two assets in one numeraire; baseline ends before today's observation.
    spread = [math.log(r[1] / (r[1] / r[2])) for r in rows]
    sd = pstdev(spread[:-1])
    z = (spread[-1] - mean(spread[:-1])) / sd if sd else None
    return result(
        "Diferencial EUR/USD respecto a las 60 sesiones anteriores",
        z_score=z,
        asof=rows[-1][0],
        training_sessions=len(spread) - 1,
        model="ratio log EUR/CHF frente a USD/CHF",
    )


@analyst(11, "account")
def allocation(a):
    if a.get("reference")=="USD":
        eq=a["equity_usd"]
        weights={p["asset"]:float(p["value_usd"])/eq if eq else 0 for p in a["balances"]}
        return result(f"Patrimonio paper {eq:.2f} USD",reference="USD",equity_usd=eq,weights=weights,hhi=sum(v*v for v in weights.values()))
    weights = {
        p["asset"]: float(p["value_chf"]) / a["equity_chf"] if a["equity_chf"] else 0
        for p in a["balances"]
    }
    return result(
        f"Patrimonio paper {a['equity_chf']:.2f} CHF",
        equity_chf=a["equity_chf"],
        weights=weights,
        hhi=sum(v * v for v in weights.values()),
    )


@analyst(12, "account")
def accounting(a):
    if a.get("reference")=="USD":
        diff=round(sum(float(p["value_usd"]) for p in a["balances"])-a["equity_usd"],8)
        return result(f"Diferencia USD {diff:.4f}",reference="USD",difference_usd=diff,reconciled=abs(diff)<=.02,assets=len(a["balances"]))
    difference = round(
        sum(float(p["value_chf"]) for p in a["balances"]) - a["equity_chf"], 8
    )
    return result(
        f"Diferencia entre saldos y patrimonio {difference:.4f} CHF",
        difference_chf=difference,
        reconciled=abs(difference) <= 0.02,
        assets=len(a["balances"]),
    )


@analyst(13, "account")
def risk(a):
    flags = [k for k in ("halted", "reconciliation_required") if a.get(k)]
    ref=a.get("reference","CHF")
    cash=a["cash_usd" if ref=="USD" else "cash_chf"]
    if cash < 0:
        flags.append("negative_cash")
    if a["mode"] != "paper":
        flags.append("invalid_mode")
    return result(
        "Veto: "
        + (
            ", ".join(flags) if flags else "sin incidencias en los controles observados"
        ),
        veto=bool(flags),
        reasons=flags,
        **({"cash_usd":cash,"reference":"USD"} if ref=="USD" else {"cash_chf":cash}),
    )


@analyst(14, "orders")
def execution(orders):
    counts = Counter(o.get("status", "filled") for o in orders)
    return result(
        f"{len(orders)} recibos en la ventana del motor",
        statuses=dict(counts),
        fees_chf=round(sum(o.get("fee_chf", 0) for o in orders), 8),
        receipt_count=len(orders),
    )


@analyst(15, "orders")
def tax(orders):
    years = {}
    for o in orders:
        if o.get("status", "filled") not in ("filled", "partially_filled"):
            continue
        year = o["at"][:4]
        years[year] = round(years.get(year, 0) + abs(o.get("gross_chf", 0)), 8)
    return result(
        "Volumen bruto por año en la ventana de recibos paper",
        turnover_chf=years,
        receipt_count=len(orders),
        classification=None,
    )


@analyst(16, "account")
def currency(a):
    if a.get("reference")=="USD":
        parts={p["asset"]:float(p["value_usd"]) for p in a["balances"]}
        return result("Saldos valorados en USD",reference="USD",parts_usd=parts,total_usd=sum(parts.values()))
    parts = {
        p["asset"]: float(p["quantity"]) * float(p["price_chf"]) for p in a["balances"]
    }
    return result(
        f"{len(parts)} saldos revalorados en CHF",
        parts_chf=parts,
        total_chf=sum(parts.values()),
    )


@analyst(17, "venues")
def route(v):
    costs = {q["venue"]: q["ask"] * (1 + q["fee"]) for q in v}
    cheapest = min(costs, key=costs.get)
    return result(
        f"Mejor oferta de {len(v)} rutas observadas: {cheapest}",
        selected=cheapest,
        unit_cost_chf=costs,
        asset=v[0]["asset"],
    )


@analyst(18, "venues")
def arbitrage(v):
    edges = [
        (d["bid"] * (1 - d.get("sell_fee",d["fee"])) - s["ask"] * (1 + s["fee"]), s["venue"], d["venue"])
        for s in v
        for d in v
        if s["venue"] != d["venue"] and s["asset"] == d["asset"]
    ]
    if not edges:
        return result("Abstención: solo se observa una ruta vigente; hacen falta al menos dos.", route_count=len(v),
                      positive=None, edge_chf=None, screening="abstain")
    net, src, dst = max(edges)
    return result(
        f"Diferencial indicativo entre rutas observadas: {net:.6f} CHF por BTC.",
        edge_chf=net,
        from_venue=src,
        to_venue=dst,
        positive=net > 0,
        route_count=len(v), screening="positive" if net>0 else "abstain",
    )


@analyst(19, "fx")
def regime(f):
    r = returns([x[1] for x in f["rows"][-61:]])
    vol = pstdev(r[-10:])
    ref = pstdev(r[:-10])
    state = "volatilidad elevada" if vol > ref else "volatilidad contenida"
    return result(state, vol_recent=vol, vol_baseline=ref, asof=f["rows"][-1][0])


@analyst(20, "fx")
def contagion(f):
    rows = f["rows"][-61:]
    euro = returns([r[1] for r in rows])
    dollar = returns([r[1] / r[2] for r in rows])
    rho = correlation(euro, dollar) if pstdev(euro) and pstdev(dollar) else None
    return result(
        "Correlación observada de EUR y USD frente al CHF",
        pearson=rho,
        sessions=len(euro),
        asof=rows[-1][0],
    )


@analyst(21, "league")
def evolution(l):
    best = max(l["candidates"], key=lambda x: x["validation_score"])
    return result(
        f"Mejor candidato en selección: {best['id']}",
        id=best["id"],
        parent=best["parent"],
        validation_score=best["validation_score"],
        descendants=sum(c["parent"] is not None for c in l["candidates"]),
    )


@analyst(22, "account")
def stress(a):
    if a.get("reference")=="USD":
        shocks={p["asset"]:0 if p["asset"]=="USD_cash" else -.45 for p in a["balances"]}
        loss=sum(float(p["value_usd"])*shocks[p["asset"]] for p in a["balances"])
        return result(f"Escenario adverso {loss:.2f} USD",reference="USD",change_usd=loss,after_usd=a["equity_usd"]+loss,shocks=shocks)
    shocks = {"CHF": 0, "USD": -0.08, "EUR": -0.06, "BTC": -0.35, "ETH": -0.45}
    loss = sum(
        float(p["value_chf"]) * shocks.get(p["asset"], -0.2) for p in a["balances"]
    )
    return result(
        f"Escenario adverso: {loss:.2f} CHF",
        change_chf=loss,
        after_chf=a["equity_chf"] + loss,
        shocks=shocks,
    )


@analyst(23, "account", "books")
def twin(a, books):
    marks = {p["asset"]: float(p["value_chf"]) for p in a["balances"]}
    cash = marks.pop("CHF", 0.0)
    missing = []
    for p in a["balances"]:
        if p["asset"] == "CHF":
            continue
        if p["asset"] not in books:
            missing.append(p["asset"])
            continue
        cash += float(p["quantity"]) * books[p["asset"]]["bid"] * 0.999
    return result(
        "Liquidación hipotética a bid y 10 pb por lado",
        valued_chf=cash,
        unpriced=missing,
        complete=not missing,
        mid_value_chf=a["equity_chf"],
    )


@analyst(24, "account")
def micro(a):
    if a.get("reference")=="USD":
        cents=max(0,round(a["cash_usd"]*100))
        if not cents:return result("Sin efectivo disponible",reference="USD",cash_cents=0,eligible=False)
        m=microcapital(cash_cents=cents,notional_cents=max(1,cents//10),roundtrip_fixed_cents=12,roundtrip_bps=20,target_bps=40)
        return result("Escenario de costes USD",reference="USD",cash_cents=cents,**m)
    cents = max(0, round(a["cash_chf"] * 100))
    if cents == 0:
        return result("Sin efectivo disponible", cash_cents=0, eligible=False)
    m = microcapital(
        cash_cents=cents,
        notional_cents=max(1, cents // 10),
        roundtrip_fixed_cents=10,
        roundtrip_bps=20,
        target_bps=40,
    )
    return result(
        f"Umbral de rentabilidad {m['break_even_bps']} pb en el escenario",
        cash_cents=cents,
        **m,
    )


@analyst(25, "books")
def adversary(b):
    from paper_trading.v2_sizing import FEE, SLIPPAGE
    recargos = float((FEE + SLIPPAGE) * 2 * 10000)
    costs = {k: 10000 * (v["ask"] / v["bid"] - 1) + recargos for k, v in b.items()}
    return result(
        f"Coste indicativo de ida y vuelta: diferencial observado y {recargos:.0f} pb de comisión y deslizamiento.",
        min_edge_required_bps=costs,
        max_cost_asset=max(costs, key=costs.get),
    )


@analyst(26, "books")
def data_quality(b):
    crossed = [k for k, v in b.items() if not 0 < v["bid"] <= v["ask"]]
    aged = [k for k, v in b.items() if v["age_s"] < 0 or v["age_s"] > 60]
    return result(
        "Control de orden de precios y antigüedad",
        crossed=crossed,
        older_than_60s_or_future=aged,
        checked=len(b),
    )


@analyst(27, "policy")
def security(p):
    issues = []
    if p["mode"] != "paper":
        issues.append("modo distinto de paper")
    if p["live_authority"]:
        issues.append("autoridad de dinero real")
    if p["secrets_in_sandbox"]:
        issues.append("variables sensibles en el entorno del agente")
    return result(
        f"{len(issues)} incidencias en la política observable",
        issues=issues,
        mode=p["mode"],
        checks=3,
    )


@analyst(28, "health")
def infra(h):
    return result(
        f"Integridad SQLite: {h['quick_check']}",
        database_bytes=h["bytes"],
        quick_check=h["quick_check"],
        disk_free_gib=round(h["free"] / (1024**3), 2),
    )


@analyst(29, "fx")
def expiry(f):
    r = returns([row[1] for row in f["rows"][-83:]])
    score = [int((a > 0) == (b > 0)) for a, b in zip(r, r[1:])]
    recent = mean(score[-20:])
    prior = mean(score[:-20])
    return result(
        "Deterioro de acierto del momentum diario a un paso",
        recent_hit_rate=recent,
        prior_hit_rate=prior,
        review=recent + 0.1 < prior,
        asof=f["rows"][-1][0],
    )


@analyst(30, "model")
def model_audit(m):
    n = m["updates"]
    return result(
        f"{n} predicciones previas con desenlace",
        mean_brier=m["squared_error"] / n if n else None,
        baseline_brier=0.25,
        empirical_brier=m.get("baseline_squared_error",0)/n if n and m.get("comparable_labels")==n else None,
        scored=n,
        asof=m["asof"],
    )


@analyst(31, "storage")
def memory(s):
    return result(
        f"{s['reviews']} evaluaciones archivadas localmente",
        review_rows=s["reviews"],
        cycles=s["cycles"],
        source_bytes=s["bytes"],
    )


@analyst(32, "model")
def incremental(m):
    return result(
        "SGD logístico EUR/CHF con etiqueta diferida",
        version=m["updates"],
        bias=m["bias"],
        weight=m["weight"],
        last_label=m["last_label"],
        asof=m["asof"],
    )


@analyst(33, "league")
def rl(l):
    q = l["weights"]
    advantage = mean(row["q"][1] - row["q"][0] for row in q)
    return result(
        "Política Q-learning aprendida en EUR/CHF histórico",
        mean_long_advantage=advantage,
        states=len(q),
        candidate=l["selected"],
        holdout_return=l["holdout_result"]["net_return"],
    )


@analyst(34, "league")
def compare(l):
    model = l["holdout_result"]["net_return"]
    cash = l["holdout_cash"]["net_return"]
    hold = l["holdout_hold_eur"]["net_return"]
    return result(
        "Comparación en el tramo reservado",
        candidate_return=model,
        cash_return=cash,
        hold_return=hold,
        beats_references=model > max(cash, hold),
        promotion=l["promotion"],
    )


@lru_cache(maxsize=8)
def local_inference(returns, model):
    from engines.inference.router import classify
    return classify(list(returns), local_model=model)


@analyst(35, "fx")
def router(f):
    r = returns([row[1] for row in f["rows"][-6:]])
    out = local_inference(tuple(r), f.get("local_model"))
    return result(
        "Clasificación consultiva con " + out["engine"], input_net_return=sum(r), **out
    )


@analyst(36, "performance")
def supervisor(p):
    used = p["last_cycle_ms"]
    return result(
        "Capacidad del proceso y duración del ciclo precedente",
        logical_cpus=p["cores"],
        last_cycle_ms=used,
        budget_ms=p["budget_ms"],
        over_budget=used > p["budget_ms"] if used is not None else None,
    )


@analyst(37, "queue")
def orchestrator(q):
    available = [
        j
        for j in q
        if j["status"] == "queued" and j["available"] <= j["now"] < j["expires"]
    ]
    next_job = (
        min(available, key=lambda j: (j["expires"], j["id"])) if available else None
    )
    return result(
        "Selección por vencimiento en la cola local",
        status_counts=dict(Counter(j["status"] for j in q)),
        next_eligible=next_job["id"] if next_job else None,
    )


@analyst(38, "orders", "queue")
def costs(o, q):
    fees = sum(x.get("fee_chf", 0.0) for x in o)
    return result(
        "Coste de ejecución paper y trabajos de investigación locales",
        paper_fees_chf=fees,
        jobs=len(q),
        budget_excess_jobs=[j["id"] for j in q if j["budget_chf"] > 0],
    )


@analyst(39, "replica")
def sync(m):
    return result(
        "Huella del último ciclo comprometido frente a la réplica",
        cycle=m["cycle"],
        source_sha256=m["source_hash"],
        replica_sha256=m["replica_hash"],
        matched=m["source_hash"] == m["replica_hash"],
        retained=m["entries"],
    )


@analyst(40, "recovery")
def recovery(r):
    return result(
        "Ensayo de restauración del manifiesto de ciclos SQLite en memoria",
        quick_check=r["quick_check"],
        restored_manifests=r["rows"],
        latest_cycle=r["last"],
        verified=r["verified"],
    )
