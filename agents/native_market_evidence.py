"""Lectura local y análisis portátil de evidencia nativa. Solo papel, sin votos.

extract() obtiene datos en el propietario y solo exporta observaciones públicas,
contadores de lecturas físicas y cobertura anónima de la liquidación hipotética.
calculate() no hace E/S. El mismo paquete sellado se puede evaluar y contrastar
en un auxiliar que disponga exclusivamente de la biblioteca estándar de Python.
"""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Context, Decimal as D, ROUND_CEILING, ROUND_FLOOR, localcontext
from hashlib import sha256
from itertools import combinations
import json
import math
from pathlib import Path
import re
import sqlite3
from statistics import median, pstdev
import zlib

SCOPE = "native_market_shadow_v1"
ROLES = (3, 7, 8, 10, 17, 18, 19, 20, 23, 25, 26, 35)
DAY = 86400
MAX_SKEW_S = 10
BAD = (KeyError, ValueError, TypeError, IndexError, ArithmeticError, OSError, AttributeError)
FEES = ("step", "min_quantity", "min_notional", "fee_fraction", "minimum_fee", "slippage", "quantity")
BOOK = ("bid", "ask", "bid_at", "ask_at", "received_at", "bid_size", "ask_size")


def _epoch(v):
    if isinstance(v, str) and "T" in v:
        date = datetime.fromisoformat(v)
        if not date.tzinfo:
            raise ValueError("timezone")
        v = date.timestamp()
    n = float(v)
    if isinstance(v, bool) or not 0 < n < 253402300799:
        raise ValueError("timestamp")
    return n


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _number(v):
    if isinstance(v, bool) or len(str(v)) > 36:
        raise ValueError("number")
    x = D(str(v))
    if not x.is_finite() or not -20 <= x.as_tuple().exponent <= 20 or abs(x) > D("1e22"):
        raise ValueError("range")
    return x


def _instrument(market, currency=None, base=None):
    # No unverified aliases or cross-currency equivalence. Kraken uses ZUSD
    # for a small historical group of pairs, not for every symbol ending in Z.
    if not isinstance(market, str) or not re.fullmatch(r"(kraken|gate|mexc):[A-Z0-9_]{2,32}", market):
        raise ValueError("market")
    venue, symbol = market.split(":")
    quote = "USDT" if symbol.endswith("USDT") else "USD" if symbol.endswith("USD") else None
    if not quote or (currency is not None and quote != currency):
        raise ValueError("currency")
    asset = symbol[:-len(quote)].removesuffix("_")
    if venue == "kraken":
        asset = {"XXBTZ": "BTC", "XXBT": "BTC", "XBT": "BTC", "XETHZ": "ETH",
                 "XXMRZ": "XMR", "XXRPZ": "XRP", "XLTCZ": "LTC", "XZECZ": "ZEC",
                 "XXLMZ": "XLM", "XETCZ": "ETC", "XDG": "DOGE"}.get(asset, asset)
    if not asset.isalnum() or (base is not None and asset != base):
        raise ValueError("asset")
    return venue, asset, quote


def _read(path, sql, args=()):
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.05)) as con:
            return con.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def _entries(root, now):
    rows = _read(root / "hybrid-learning-v93.sqlite3", """
        SELECT market,currency,entered,entry,commitment FROM paired15 INDEXED BY paired15_cohort
        WHERE entered BETWEEN ? AND ? AND reread=0 AND length(entry)<=65536
        ORDER BY entered DESC LIMIT 48""", (now-60, now))
    for key, currency, entered, blob, digest in rows:
        try:
            decoder = zlib.decompressobj()
            raw = decoder.decompress(blob, 65536)
            if not decoder.eof or decoder.unused_data or sha256(raw).hexdigest() != digest:
                continue
            row = json.loads(raw)
            if (row["version"] != "paired15-v1" or row["market"] != key
                    or row["currency"] != currency or row["at"] != entered
                    or not entered <= row["frozen_at"] <= min(now, entered+10)):
                continue
            _instrument(key, currency, row["base"])
            yield row
        except BAD + (zlib.error, RecursionError):
            continue


def _rates(root, now):
    try:
        with (root / "agent-public-sources.json").open("rb") as f:
            snapshot = json.loads(f.read(4*1024**2))["official_macro"]
        data = snapshot["data"]
        raw = json.dumps(data, sort_keys=True, allow_nan=False).encode()
        capture = _epoch(snapshot["timestamp"])
        if sha256(raw).hexdigest() != snapshot["digest"] or not 0 <= now-capture <= DAY:
            return {}
        result = {"capture": capture}
        for key in ("fed_rate", "ecb_rate"):
            row = max(data[key], key=lambda r: r["date"])
            at = _epoch(row["date"] + "T00:00:00+00:00")
            if at <= capture and now-at <= 7*DAY and _epoch(row.get("published") or capture) <= capture:
                result[key] = [at, float(_number(row["value"]))]
        return result
    except BAD + (RecursionError,):
        return {}


def _physical(root, now):
    # native_shadow and native_provider_readouts validate provenance, backend
    # and job linkage BEFORE insertion. Never use simulations or export IDs.
    source = root / "native-shadow.sqlite3"
    rows = _read(source, """SELECT provider,backend,received,expires,accepted
                         FROM provider_readouts ORDER BY rowid DESC LIMIT 32""")
    rows += _read(source, """SELECT 'Belenos',backend,received,expires,accepted
                         FROM hardware ORDER BY rowid DESC LIMIT 32""")
    result = []
    for provider, backend, received, expires, accepted in rows:
        try:
            known = ((provider == "IQM Resonance" and backend in ("garnet", "emerald"))
                     or (provider == "Belenos" and backend == "qpu:belenos")
                     or (provider == "Quafu-SQC" and backend in ("Dongling", "Miaofeng", "Baihua", "Yunmeng", "Haituo"))
                     or (provider == "Open Quantum" and re.fullmatch(
                         r"[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}", backend)))
            if known and accepted in (0, 1) and 0 <= now-_epoch(received) < DAY:
                result.append([_epoch(received), _epoch(expires), accepted])
        except BAD:
            continue
    return result


def _liquidation(state, now):
    try:
        p = state["native_portfolio"]
        at = _epoch(p["asof"])
        if (p["reference"] != "USD" or p.get("mode") != "paper" or p["valuation_fresh"] is not True
                or not 0 <= now-at <= 60 or p["exit_status"] != "l2_estimate"):
            return {}
        current, exit_value = _number(p["equity_usd"]), _number(p["exit_value_usd"])
        if current > 0 and exit_value >= 0:
            return {"at": at, "change_bps": float((exit_value/current-1)*10000)}
    except BAD:
        pass
    return {}


def _add_bars(bars, market, series, cutoff):
    if market in bars or len(bars) >= 12:
        return
    try:
        _instrument(market)
        rows = [[_epoch(t), float(_number(p)), _epoch(k)] for t,p,k in series[-40:]]
        if (len(rows) >= 6 and 0 <= cutoff-rows[-1][0] < 300
                and all(t <= k <= cutoff and t % 300 == 0 and p > 0 for t,p,k in rows)
                and all(b[0]-a[0] == 300 for a,b in zip(rows, rows[1:]))):
            bars[market] = rows
    except BAD:
        pass


def _book(key, q, observed, paired=None):
    _instrument(key, q.get("currency"))
    if not paired and q.get("currency") not in ("USD", "USDT"):
        raise ValueError("currency")
    values = {k: str(_number(q[k])) for k in BOOK if k in q and not k.endswith("_at")}
    values.update({k: _epoch(q[k]) for k in ("bid_at", "ask_at")})
    values.update(at=observed, origin="paired15" if paired else "state")
    if paired:
        values.update({k: str(_number(paired[k])) for k in FEES})
        values["received_at"] = _epoch(q["received_at"])
    return values


def extract(root, state, now):
    """No network access. Bounded read-only queries, no portfolio or job IDs."""
    root, now = Path(root), _epoch(now)
    bars, books = {}, {}
    series_by_market = state.get("native_market_bars")
    for market, series in (list(series_by_market.items())[:12] if isinstance(series_by_market, dict) else []):
        _add_bars(bars, market, series, now)
    for row in _entries(root, now):
        market = row["market"]
        _add_bars(bars, market, row.get("closed_bars"), row["at"])
        try:
            if market not in books:
                books[market] = _book(market, row["quote"], row["at"], row)
        except BAD:
            continue
    state_books = state.get("books")
    for market, q in (list(state_books.items())[:12] if isinstance(state_books, dict) else []):
        try:
            observed = _epoch(state["asof"])
            if market not in books and 0 <= now-observed <= 60:
                books[market] = _book(market, q, observed)
        except BAD:
            continue
    packet = dict(scope=SCOPE, now=now, books=books, bars=bars, rates=_rates(root, now),
                  physical=_physical(root, now), liquidation=_liquidation(state, now),
                  pair=_verified_pair(state.get("native_market_pair"), now))
    # Hard ceiling on the canonical uncompressed payload too.
    while len(json.dumps(packet, sort_keys=True, allow_nan=False).encode()) > 44000:
        if len(bars) > 2:
            bars.popitem()
        elif books:
            books.popitem()
        else:
            break
    return packet


def _review(summary, source, at, kind="mercado", **metrics):
    return dict(summary=summary, metrics=dict(scope=SCOPE, execution_authority=False, **metrics),
                kind=kind, source=source, status="funcional" if at else "sin datos",
                quality="Evidencia nativa en sombra" if at else "Datos insuficientes",
                data_at=_iso(at) if at else None, duration_ms=None)


def _context(packet, now, out):
    rates = packet.get("rates") or {}
    if "fed_rate" in rates and "ecb_rate" in rates and 0 <= now-rates["capture"] <= DAY:
        at = min(rates["fed_rate"][0], rates["ecb_rate"][0])
        if at >= now-7*DAY and max(rates[k][0] for k in ("fed_rate", "ecb_rate")) <= rates["capture"]:
            gap = round(rates["fed_rate"][1]-rates["ecb_rate"][1], 8)
            policy = {key: dict(date=_iso(rates[key][0])[:10], value_pct=rates[key][1])
                      for key in ("fed_rate", "ecb_rate")}
            out[3] = _review(f"EFFR de EE. UU. menos facilidad de depósito del BCE: {gap:+.2f} pp.",
                             "Fed de Nueva York y BCE · tasas oficiales", at, policy_rates=policy,
                             usd_eur_spread_pp=gap, captured_at=_iso(rates["capture"]))
    samples = [(t, end, ok) for t,end,ok in packet.get("physical", [])
               if 0 <= now-t < DAY and ok in (0, 1)]
    if samples:
        accepted = sum(ok for _,_,ok in samples)
        timely = sum(ok for t,end,ok in samples if t < end)
        out[7] = _review(f"QPU físicas: {accepted} de {len(samples)} lecturas superaron calidad, "
                         f"{timely} también llegaron a tiempo. Aplicabilidad al lote sin verificar.",
                         "native-shadow · recibos físicos verificados", min(t for t,_,_ in samples),
                         "diagnóstico", physical_sample=len(samples), accepted=accepted,
                         accepted_timely=timely, rejected=len(samples)-accepted)
    info = packet.get("liquidation") or {}
    if info and 0 <= now-info["at"] <= 60:
        out[23] = _review(f"Liquidación hipotética completa en USD. Variación frente a la marca a bid "
                          f"{info['change_bps']:+.2f} pb.", "Cartera paper · valoración L2 completa",
                          info["at"], "simulacion", complete=True, change_bps=info["change_bps"])


def _returns(prices):
    return [b/a-1 for a,b in zip(prices, prices[1:])]


def _series(packet, now, out):
    bars = {}
    for key in sorted(packet.get("bars", {})):
        _add_bars(bars, key, packet["bars"][key], now)
    source = "OHLC nativo público · cierres contiguos de 5 min"
    # Selection is fixed by freshness, coverage and instrument, never by return.
    ranked = sorted(bars, key=lambda k: (-bars[k][-1][0], -len(bars[k]), k))
    for key in ranked:
        rows = bars[key]
        values = _returns([p for _,p,_ in rows])
        end = rows[-1][0]
        if 35 not in out and all(abs(x) <= 1 for x in values[-5:]):
            total = math.fsum(values[-5:])
            regime = "up" if total > 0 else "down" if total < 0 else "flat"
            out[35] = _review(f"{key} · régimen {regime} por suma de cinco rendimientos de 5 min.",
                              source, end, market=key, engine="deterministic", regime=regime,
                              reason="deterministic_default", input_net_return=total)
        if 19 not in out and len(values) >= 30:
            recent, baseline = pstdev(values[-10:]), pstdev(values[:-10])
            sign = "superior a" if recent > baseline else "igual o inferior a"
            out[19] = _review(f"{key} · volatilidad de los últimos 10 retornos de 5 min {sign} la previa.",
                              source, end, market=key, vol_recent=recent, vol_baseline=baseline,
                              baseline_intervals=len(values)-10, interval_s=300)
    # Decimal.ln is correctly rounded on every platform. Platform libm.log
    # can change the last digit of a z-score, invalidating a remote receipt.
    logs = {}
    for a,b in combinations(ranked, 2):
        _, x, q = _instrument(a)
        _, y, r = _instrument(b)
        n = min(len(bars[a]), len(bars[b]))
        end = bars[a][-1][0]
        if x == y or q != r or n < 31 or end != bars[b][-1][0]:
            continue
        first, second = [[p for _,p,_ in bars[k][-n:]] for k in (a,b)]
        if 10 not in out:
            with localcontext(Context(prec=24)):
                for key in (a,b):
                    if key not in logs:
                        logs[key] = [D(str(p)).ln() for _,p,_ in bars[key]]
                spreads = [float(i-j) for i,j in zip(logs[a][-n:], logs[b][-n:])]
            sigma = pstdev(spreads[:-1])
        if 10 not in out and sigma > 1e-12:
            z = (spreads[-1]-math.fsum(spreads[:-1])/(n-1))/sigma
            out[10] = _review(f"{a} / {b} · diferencial logarítmico a {z:+.2f} desviaciones de la media.",
                              source, end, pair=[a,b], currency=q, z_score=z, training_sessions=n-1,
                              interval_s=300)
        u,v = _returns(first), _returns(second)
        if 20 not in out and min(pstdev(u), pstdev(v)) > 1e-12:
            mu, mv = math.fsum(u)/len(u), math.fsum(v)/len(v)
            rho = math.fsum((i-mu)*(j-mv) for i,j in zip(u,v))/(len(u)*pstdev(u)*pstdev(v))
            rho = max(-1., min(1., rho))
            out[20] = _review(f"{a} y {b} · correlación de retornos sincronizados de 5 min {rho:+.3f}.",
                              source, end, pair=[a,b], currency=q, pearson=rho, sessions=n-1, interval_s=300)
        if 10 in out and 20 in out:
            break


def _fee(q, gross):
    if "increment" in q:
        return max(q["minimum_fee"], gross*q["fee_fraction"]).quantize(q["increment"], rounding=ROUND_CEILING)
    # Same native ticket and upward cent rounding as the paired15 experiment.
    return max(q["minimum_fee"], (gross*q["fee_fraction"]).quantize(D(".01"), rounding=ROUND_CEILING))


def _cashflows(q, lot):
    if (lot <= 0 or lot < q["min_quantity"] or lot > min(q["bid_size"], q["ask_size"])
            or lot % q["step"]):
        raise ValueError("depth_or_lot")
    buy = lot*q["ask"]*(1+q["slippage"])
    sell = lot*q["bid"]*(1-q["slippage"])
    if min(buy, sell) < q["min_notional"]:
        raise ValueError("notional")
    if "increment" in q:
        # Reproduce native_currency.settle without market or ledger access.
        buy = buy.quantize(q["increment"], rounding=ROUND_CEILING)
        sell = sell.quantize(q["increment"], rounding=ROUND_FLOOR)
    if sell <= _fee(q, sell) or buy <= _fee(q, buy):
        raise ValueError("notional")
    return buy+_fee(q, buy), sell-_fee(q, sell), sell


def _hurdle(q):
    spent, _, gross = _cashflows(q, q["quantity"])
    # Solve gross - ceil_fee(gross) >= spent, including minimum commission.
    target = spent
    for _ in range(32):
        revised = spent + _fee(q, target)
        if revised == target:
            return float(10000*(target/gross-1))
        target = revised
    raise ValueError("fee")


def _pair_costs(a, b):
    scale = 10**max(0, -a["step"].as_tuple().exponent, -b["step"].as_tuple().exponent)
    step = D(math.lcm(int(a["step"]*scale), int(b["step"]*scale)))/scale
    cap = min(q[k] for q in (a,b) for k in ("bid_size", "ask_size", "quantity"))
    lot = (cap//step)*step
    return lot, [_cashflows(q, lot) for q in (a,b)]


def _verified_pair(rows, now):
    """Accept or reject a dedicated Gate/MEXC capture as one dated unit.

    Return an allow-listed public subset. Never substitute one leg from a
    different snapshot or apply the owner's fee schedule to a paired15 ticket.
    """
    if not isinstance(rows, list) or len(rows) != 2:
        return []
    clean, quotes, times = [], [], []
    try:
        for row in rows:
            key = row["market"]
            venue, base, currency = _instrument(key, row["currency"], row["base"])
            if (venue not in ("gate", "mexc") or currency != "USDT"
                    or key != venue+":"+base+("_" if venue == "gate" else "")+currency):
                return []
            at, catalog = _epoch(row["at"]), _epoch(row["catalog_at"])
            received = _epoch(row["received_at"])
            trade_times = [_epoch(row[k]) for k in ("bid_at", "ask_at")]
            if not (now-60 <= min(trade_times) <= max(trade_times) <= received <= at <= now
                    and now-21600 < catalog <= received):
                return []
            times.extend(trade_times+[received])
            q = {k: _number(row[k]) for k in FEES + ("bid", "ask", "bid_size", "ask_size",
                                                     "increment", "catalog_fee_bps")}
            if (min(q.values()) < 0 or q["bid"] <= 0 or q["ask"] < q["bid"]
                    or min(q["step"], q["min_notional"], q["min_quantity"]) <= 0
                    or q["increment"] != D(".01") or q["fee_fraction"] >= 1 or q["slippage"] >= 1
                    or q["fee_fraction"]*10000 < q["catalog_fee_bps"]):
                return []
            quotes.append(q)
            clean.append(dict(market=key, base=base, currency=currency, at=at, catalog_at=catalog,
                              bid_at=trade_times[0], ask_at=trade_times[1], received_at=received,
                              **{k:str(v) for k,v in q.items()}))
        a,b = clean
        if (a["market"] == b["market"] or a["base"] != b["base"] or a["at"] != b["at"]
                or max(times)-min(times) > MAX_SKEW_S):
            return []
        _, flows = _pair_costs(*quotes)
        if any(buy > 10 for buy, sell, gross in flows):
            return []
    except BAD:
        return []
    return clean


def _routes(routes, out, *, native=False):
    source = ("Gate y MEXC · L2 público con costes paper nativos, sin transferencias" if native else
              "paired15 · dos libros L2 con comisión y deslizamiento, sin transferencias")
    for left, right in combinations(routes, 2):
        x, y = _instrument(left), _instrument(right)
        if x[0] == y[0] or x[1:] != y[1:]:
            continue
        a,b = routes[left], routes[right]
        times = [q[k] for q in (a,b) for k in ("bid_at", "ask_at", "received_at")]
        if max(times)-min(times) > MAX_SKEW_S:
            continue
        try:
            lot, (aa, bb) = _pair_costs(a,b)
        except BAD:
            continue
        unit = {left: float(aa[0]/lot), right: float(bb[0]/lot)}
        selected = min(unit, key=unit.get)
        edge, buy, sell = max(((bb[1]-aa[0])/lot, left, right), ((aa[1]-bb[0])/lot, right, left))
        shared = dict(asset=x[1], currency=x[2], quantity=str(lot), route_count=2,
                      skew_s=max(times)-min(times), indicative_only=True)
        if native:
            shared.update(
                catalog_fee_bps={k:float(q["catalog_fee_bps"]) for k,q in routes.items()},
                paper_fee_bps={k:float(10000*q["fee_fraction"]) for k,q in routes.items()},
                paper_min_fee={k:float(q["minimum_fee"]) for k,q in routes.items()},
                slippage_bps={k:float(10000*q["slippage"]) for k,q in routes.items()},
                catalog_at={k:_iso(q["catalog_at"]) for k,q in routes.items()})
        tied = aa[0] == bb[0]
        label = f"Empate entre {left} y {right}" if tied else f"Menor coste indicativo en {selected}"
        out[17] = _review(f"{label} a igual cantidad ({unit[selected]:.8g} {x[2]} por unidad).",
                          source, min(times), selected=selected, tied=tied, unit_cost_quote=unit, **shared)
        out[18] = _review(f"{buy} → {sell} · diferencial indicativo {edge*lot:+.6g} {x[2]} "
                          f"por {lot} {x[1]} antes de transferencias.", source, min(times),
                          edge_quote=float(edge), lot_edge_quote=float(edge*lot),
                          from_venue=buy, to_venue=sell, positive=edge > 0, **shared)
        break


def _books(packet, now, out):
    checked, crossed, aged, spreads, routes, costs = {}, [], [], {}, {}, {}
    source = "Libros públicos nativos · instantáneas fechadas del ciclo o de paired15"
    books = packet.get("books", {})
    for key in sorted(books):
        try:
            _instrument(key)
            row = books[key]
            observed = _epoch(row["at"])
            if not 0 <= now-observed <= 60:
                continue
            bid, ask = _number(row["bid"]), _number(row["ask"])
            times = [_epoch(row[k]) for k in ("bid_at", "ask_at")]
            received = _epoch(row.get("received_at", observed))
            checked[key] = observed
            if not 0 < bid <= ask:
                crossed.append(key)
            if not now-60 <= min(times) <= max(times) <= received <= observed:
                aged.append(key)
            if key in crossed or key in aged:
                continue
            spreads[key] = (float(20000*(ask-bid)/(ask+bid)), min(times))
            if row["origin"] != "paired15":
                continue
            q = {k: _number(row[k]) for k in FEES + ("bid_size", "ask_size")}
            if (min(q.values()) < 0 or q["step"] <= 0 or q["quantity"] <= 0
                    or q["fee_fraction"] >= 1 or q["slippage"] >= 1):
                continue
            q.update(bid=bid, ask=ask, bid_at=times[0], ask_at=times[1], received_at=received)
            routes[key] = q
            costs[key] = _hurdle(q)
        except BAD:
            continue
    if checked:
        out[26] = _review(f"{len(checked)} libros comprobados. {len(crossed)} precios inválidos o cruzados "
                          f"y {len(aged)} marcas temporales fuera de plazo.", source, min(checked.values()),
                          "diagnóstico", checked=len(checked), crossed=crossed, older_than_60s_or_future=aged)
    if spreads:
        ages = [now-t for _,t in spreads.values()]
        out[8] = _review(f"{len(ages)} libros vigentes. Antigüedad mediana {median(ages):.2f} s "
                         f"y máxima {max(ages):.2f} s.", source, min(t for _,t in spreads.values()),
                         max_age_s=max(ages), median_age_s=median(ages),
                         spreads_bps={k:v for k,(v,_) in spreads.items()})
    if costs:
        high = max(costs, key=costs.get)
        out[25] = _review(f"{high} exige el mayor aumento indicativo del bid para cubrir ida y vuelta "
                          f"({costs[high]:.2f} pb).", "paired15 · lotes, profundidad, comisión y deslizamiento",
                          min(spreads[key][1] for key in costs), min_edge_required_bps=costs, max_cost_asset=high)
    pair = _verified_pair(packet.get("pair"), now)
    if pair:
        comparable = {row["market"]: {k: _number(v) if isinstance(v, str) else v
                                      for k,v in row.items() if k not in ("base", "market", "currency")}
                      for row in pair}
        _routes(comparable, out, native=True)
    if 17 not in out:
        _routes(dict(sorted(routes.items(), key=lambda i: -i[1]["received_at"])), out)


_WAITING = {
    3: "las dos referencias oficiales vigentes de Fed y BCE",
    7: "recibos físicos verificados de las últimas 24 h",
    8: "libros USD o USDT válidos de los últimos 60 s",
    10: "31 cierres de 5 min sincronizados con diferencial no constante",
    17: "dos centros con el mismo activo, moneda y lote comparables en 10 s",
    18: "dos centros con el mismo activo, moneda y lote comparables en 10 s",
    19: "31 cierres contiguos y recientes de 5 min",
    20: "30 retornos de dos activos en la misma moneda, sincronizados y no constantes",
    23: "valoración completa y reciente de liquidación L2 en USD",
    25: "libros nativos vigentes con lote, profundidad y tarifas verificables",
    26: "libros nativos con marcas de tiempo observadas",
    35: "seis cierres contiguos y recientes de 5 min",
}


def calculate(packet):
    """Pure and deterministic. Only process locally extracted, sealed packets."""
    if packet.get("scope") != SCOPE:
        raise ValueError("native_market_packet_scope")
    now = _epoch(packet["now"])
    out = {}
    with localcontext(Context(prec=48)):
        for section in (_context, _series, _books):
            section(packet, now, out)
    for role in ROLES:
        if role not in out:
            out[role] = _review("Esperando evidencia: " + _WAITING[role], "Sin evidencia suficiente", None)
    return {role: out[role] for role in ROLES}


def opinions(root, state, now):
    return calculate(extract(root, state, now))
