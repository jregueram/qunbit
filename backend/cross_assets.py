"""Dated cash-market references and authenticated, read-only quote adapters."""

import json
import os
import re
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta, timezone
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, Request, build_opener

import certifi

from backend.market_sources import number
from paper_trading.v2_market import FixedEndpoint

SWISS = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument"
TREASURY = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/treasury_securities_auctions_v2"
TAIWAN = {
    "twse": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "tpex": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
}
ISSUERS = {
    "twse": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
    "tpex": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
}
FUNDS = "https://openapi.twse.com.tw/v1/opendata/t187ap47_L"
ALPHA = "https://www.alphavantage.co/query?function=TIME_SERIES_DAILY&symbol=IBM&apikey=demo"
ALPACA_QUOTES = "https://data.alpaca.markets/v2/stocks/quotes/latest"
ALPACA_CLOCK = "https://paper-api.alpaca.markets/v2/clock"
ALPACA_CALENDAR = "https://paper-api.alpaca.markets/v2/calendar"
OANDA = "https://api-fxpractice.oanda.com/v3/accounts/"
STOCKS = {
    "AAPL": ("Apple", "equity"),
    "MSFT": ("Microsoft", "equity"),
    "IBM": ("IBM", "equity"),
    "NVDA": ("NVIDIA", "equity"),
    "AMZN": ("Amazon", "equity"),
    "GOOGL": ("Alphabet", "equity"),
    "META": ("Meta Platforms", "equity"),
    "JPM": ("JPMorgan Chase", "equity"),
    "SPY": ("SPDR S&P 500 ETF Trust", "etf"),
    "VOO": ("Vanguard S&P 500 ETF", "etf"),
    "VTI": ("Vanguard Total Stock Market ETF", "etf"),
    "VT": ("Vanguard Total World Stock ETF", "etf"),
    "QQQ": ("Invesco QQQ Trust", "etf"),
    "BND": ("Vanguard Total Bond Market ETF", "bond_etf"),
    "IEF": ("iShares 7–10 Year Treasury Bond ETF", "bond_etf"),
    "GLD": ("SPDR Gold Shares", "commodity_etf"),
    "SLV": ("iShares Silver Trust", "commodity_etf"),
}
from backend.equity_routes124 import EXPECTED
STOCKS.update({k:(v[1],"equity") for k,v in EXPECTED.items()})
TAIWAN_ASSETS = {
    "twse": {
        "2330": ("Taiwan Semiconductor Manufacturing", "equity"),
        "2317": ("Hon Hai Precision", "equity"),
        "00635U": ("Yuanta S&P GSCI Gold Futures ETF", "commodity_etf"),
    },
    "tpex": {"00679B": ("Yuanta U.S. Treasury 20+ Year Bond ETF", "bond_etf")},
}
CFDS = {
    "XAU_USD": ("Oro · OANDA OTC", "gold_cfd"),
    "XAG_USD": ("Plata · OANDA OTC", "silver_cfd"),
    "USB10Y_USD": ("CFD de Treasury estadounidense a 10 años", "bond_cfd"),
    "USB30Y_USD": ("CFD de Treasury estadounidense a 30 años", "bond_cfd"),
}
OPEN_SECONDS = 30
_cache = {}
_locks = {}
_lock = threading.Lock()
_tls = ssl.create_default_context(cafile=certifi.where())


def _read(url, headers=None):
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Qunbit/0.2 market research",
            **(headers or {}),
        },
    )
    with build_opener(FixedEndpoint(), HTTPSHandler(context=_tls)).open(
        request, timeout=7
    ) as response:
        body = response.read(8_000_001)
    if len(body) > 8_000_000:
        raise ValueError("Respuesta demasiado grande")
    return json.loads(body), time.time()


def _dated(value):
    try:
        instant = datetime.fromisoformat(value)
        return instant.timestamp() if instant.tzinfo else None
    except ValueError, TypeError, OverflowError:
        return None


def _day(value, tz=UTC):
    try:
        return datetime.combine(
            date.fromisoformat(value), datetime.min.time(), tzinfo=tz
        ).timestamp()
    except ValueError, TypeError:
        return None


def _row(
    venue, symbol, base, name, quote, kind, source, received, ttl, reason, **fields
):
    indicative_skew = (
        fields.get("status") == "clock_skew" and 0 < source - received <= 2
    )
    if not source or source <= 0 or (source > received and not indicative_skew):
        raise ValueError("Fecha de mercado ausente o posterior a la recepción")
    return {
        "market_key": f"{venue}:{symbol}",
        "venue": venue,
        "market_id": symbol,
        "base": base,
        "name": name,
        "quote": quote,
        "asset_class": kind,
        "source_at": source,
        "received_at": received,
        "expires_at": received + ttl,
        "bid": None,
        "ask": None,
        "last": None,
        "bid_size": None,
        "ask_size": None,
        "change_24h_pct": None,
        "quote_volume_24h": None,
        "status": "reference",
        "manual_available": False,
        "manual_reason": reason,
        "veto": reason,
        **fields,
    }


def _cached(key, seconds, loader):
    # One upstream refresh per adapter, including when several clients poll together.
    with _lock:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        now = time.time()
        valid, rows = _cache.get(key, (0, []))
        if now >= valid:
            try:
                rows = loader()
                valid = time.time() + seconds
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                IndexError,
                HTTPException,
            ):
                # Retain original observation dates. Never refresh a stale quote on error.
                valid = time.time() + min(seconds, 60)
            _cache[key] = valid, rows
        return rows


def _swiss(symbol):
    payload, received = _read(f"{SWISS}/{symbol}/USD")
    for book in payload:
        if book.get("topo") != {
            "platform": "SwissquoteCapitalMarkets",
            "server": "Live7",
        }:
            continue
        for tier in book.get("spreadProfilePrices", []):
            bid, ask = number(tier.get("bid"), True), number(tier.get("ask"), True)
            if (
                tier.get("spreadProfile") != "premium"
                or not bid
                or not ask
                or bid > ask
            ):
                continue
            stamp = number(book.get("ts"), True)
            if not stamp:
                continue
            at = stamp / 1000
            reason = "Horquilla OTC indicativa de Swissquote sin volumen de punta."
            status = "reference"
            if at > received:
                status = "clock_skew"
                reason = "Reloj de Swissquote adelantado en la recepción. Sólo referencia indicativa."
            return [
                _row(
                    "swissquote",
                    f"{symbol}USD",
                    symbol,
                    "Oro spot OTC" if symbol == "XAU" else "Plata spot OTC",
                    "USD",
                    "gold" if symbol == "XAU" else "silver",
                    at,
                    received,
                    90,
                    reason,
                    status=status,
                    bid=bid,
                    ask=ask,
                    reference_price=(bid + ask) / 2,
                    last_kind="midpoint",
                    unit="onza troy",
                    source_name="Swissquote Capital Markets · Live7 · premium",
                    expires_at=min(at, received) + 90,
                )
            ]
    return []


def _treasury():
    url = (
        TREASURY
        + "?"
        + urlencode(
            {
                "sort": "-comp_auction_close_date",
                "page[size]": 30,
                "filter": "security_type:in:(Note,Bond)",
                "fields": "cusip,security_type,security_desc,comp_auction_close_date,record_date,maturity_date,price_per_amt,high_price",
            }
        )
    )
    payload, received = _read(url)
    rows = {}
    for item in payload["data"]:
        cusip, name = item.get("cusip", ""), item.get("security_type")
        price, at, maturity = (
            number(item.get("high_price"), True),
            _day(item.get("comp_auction_close_date")),
            _day(item.get("maturity_date")),
        )
        if not (
            re.fullmatch(r"[A-Z0-9]{9}", cusip)
            and name in {"Note", "Bond"}
            and price
            and number(item.get("price_per_amt"), True) == 100
            and 0 < (_day(item.get("record_date")) or 0) <= received
            and at
            and maturity
            and at <= received < maturity
        ):
            continue
        if cusip not in rows:
            rows[cusip] = _row(
                "treasury",
                cusip,
                cusip,
                f"US Treasury {item.get('security_desc') or name} · {item['maturity_date']}",
                "USD",
                "direct_bond",
                at,
                received,
                86400,
                "Precio de adjudicación en subasta; falta un libro del mercado secundario.",
                last=price,
                last_kind="auction",
                source_date=item["comp_auction_close_date"],
                source_publication_date=item["record_date"],
                source_time_precision="day",
                maturity=item["maturity_date"],
                unit="100 USD de principal nominal",
                source_name="U.S. Treasury Fiscal Data",
            )
    return list(rows.values())


def _issuers(venue):
    payload, _ = _read(ISSUERS[venue])
    meta = {}
    for item in payload:
        symbol = (
            item.get("公司代號")
            if venue == "twse"
            else item.get("SecuritiesCompanyCode")
        )
        # A depositary receipt has a different legal interest in the issuer.
        if (
            not isinstance(symbol, str)
            or not re.fullmatch(r"[1-9]\d{3}", symbol)
            or symbol.startswith("91")
        ):
            continue
        name = (
            (item.get("英文簡稱") or item.get("公司簡稱"))
            if venue == "twse"
            else (item.get("Symbol") or item.get("CompanyAbbreviation"))
        )
        if isinstance(name, str) and name.strip():
            meta[symbol] = (name.strip(), "equity")
    return meta


def _funds():
    payload, _ = _read(FUNDS)
    meta = {}
    for item in payload:
        symbol = item.get("基金代號", "")
        # Domestic-currency, unleveraged series. Foreign-currency mirror lines
        # and leveraged/inverse funds require separate treatment.
        if not re.fullmatch(r"00(?:\d{2,4}|\d{3}[ABU])", symbol):
            continue
        name = item.get("基金英文名稱") or item.get("基金簡稱")
        description = item.get("基金類型", "")
        if not name or not isinstance(description, str):
            continue
        kind = (
            "bond_etf" if "債券" in description and "股票" not in description else "etf"
        )
        # A futures ETF can track equities, currencies or commodities.
        # Only identify the commodity when the verified issue is in our map.
        meta[symbol] = (name.strip(), kind)
    return meta


def _taiwan(venue):
    meta = dict(_cached(("issuers", venue), 86400, lambda: _issuers(venue)))
    # Issuer profiles and official fund records must agree with the venue of
    # the price. A code missing in both directories is never inferred stock.
    if venue == "twse":
        meta.update(_cached("listed_etfs", 86400, _funds))
    meta.update(TAIWAN_ASSETS[venue])
    payload, received = _read(TAIWAN[venue])
    rows = []
    for item in payload:
        symbol = (
            item.get("Code") if venue == "twse" else item.get("SecuritiesCompanyCode")
        )
        if symbol not in meta:
            continue
        roc = item.get("Date", "")
        if not re.fullmatch(r"\d{7}", roc):
            continue
        day = f"{int(roc[:3]) + 1911}-{roc[3:5]}-{roc[5:]}"
        at = _day(day, timezone(timedelta(hours=8)))
        price = number(item.get("ClosingPrice" if venue == "twse" else "Close"), True)
        if not at or at > received or not price:
            continue
        name, kind = meta[symbol]
        change = number(item.get("Change"))
        reference = price - change if change is not None and price > change else None
        rows.append(
            _row(
                venue,
                symbol,
                symbol,
                name,
                "TWD",
                kind,
                at,
                received,
                86400,
                "Cierre diario oficial; falta profundidad intradía.",
                last=price,
                last_kind="daily_close",
                instrument_id="TW:" + symbol,
                comparison_horizon="daily_close",
                session_change=change if reference else None,
                session_reference_price=reference,
                session_change_pct=(100 * change / reference) if reference else None,
                session_turnover=number(
                    item.get("TradeValue" if venue == "twse" else "TransactionAmount"),
                    True,
                ),
                source_date=day,
                source_time_precision="day",
                unit="título",
                source_name=f"{venue.upper()} OpenAPI",
            )
        )
    return rows


def _ibm():
    payload, received = _read(ALPHA)
    meta = payload["Meta Data"]
    if meta["2. Symbol"] != "IBM":
        return []
    day = meta["3. Last Refreshed"]
    at = _day(day)
    price = number(payload["Time Series (Daily)"][day]["4. close"], True)
    if not price or not at or at > received:
        return []
    older = [d for d in payload["Time Series (Daily)"] if _day(d) and d < day]
    previous_day = max(older, default=None)
    previous_price = number(
        payload["Time Series (Daily)"].get(previous_day, {}).get("4. close"), True
    )
    return [
        _row(
            "alphavantage",
            "IBM",
            "IBM",
            "IBM",
            "USD",
            "equity",
            at,
            received,
            86400,
            "Cierre diario de IBM sin volumen ejecutable.",
            last=price,
            last_kind="daily_close",
            instrument_id="US:IBM",
            comparison_horizon="daily_close",
            previous_close=previous_price,
            previous_close_date=previous_day,
            session_change_pct=100 * (price / previous_price - 1)
            if previous_price
            else None,
            source_date=day,
            source_time_precision="day",
            unit="acción",
            source_name="Alpha Vantage · serie diaria",
        )
    ]


def _executable(row, valid, reason):
    if not valid:
        return {
            **row,
            "manual_available": False,
            "veto": reason,
            "manual_reason": reason,
        }
    return {
        **row,
        "status": "observed",
        "manual_available": True,
        "manual_reason": None,
        "veto": None,
        "expires_at": min(row["expires_at"], row["source_at"] + OPEN_SECONDS),
    }


def _alpaca_headers():
    from backend.alpaca_paper99 import headers
    return headers()


def _alpaca(symbols):
    headers = _alpaca_headers()
    if not headers:
        return []
    clock, _ = _read(ALPACA_CLOCK, headers)
    payload, received = _read(
        ALPACA_QUOTES + "?" + urlencode({"symbols": ",".join(symbols), "feed": "iex"}),
        headers,
    )
    clock_at = _dated(clock.get("timestamp"))
    closes = _dated(clock.get("next_close"))
    is_open = (
        clock.get("is_open") is True
        and clock_at
        and closes
        and 0 <= received - clock_at <= OPEN_SECONDS
        and received < closes
    )
    rows = []
    for symbol in symbols:
        quote = payload["quotes"].get(symbol) or {}
        at = _dated(quote.get("t"))
        bid, ask = number(quote.get("bp"), True), number(quote.get("ap"), True)
        sizes = [number(quote.get(k), True) for k in ("bs", "as")]
        if not at or at > received or not bid or not ask or ask < bid:
            continue
        name, kind = STOCKS[symbol]
        reason = "Sesión regular cerrada o reloj de Alpaca caducado."
        valid = is_open
        if received - at >= OPEN_SECONDS:
            valid, reason = False, "Cotización IEX caducada."
        elif (
            not all(s and s.is_integer() for s in sizes)
            or quote.get("bx") != "V"
            or quote.get("ax") != "V"
            or quote.get("c") != ["R"]
        ):
            valid, reason = (
                False,
                "Punta sin lotes, plaza IEX o condición regular verificables.",
            )
        # A quoted round lot contains at least one share. Using one share per
        # published lot never assumes that every symbol has a 100-share lot.
        row = _row(
            "alpaca_iex",
            symbol,
            symbol,
            name,
            "USD",
            kind,
            at,
            received,
            OPEN_SECONDS,
            reason,
            bid=bid,
            ask=ask,
            bid_size=sizes[0],
            ask_size=sizes[1],
            unit="título",
            size_method="cota inferior de una acción por lote publicado",
            quantity_step=1,
            instrument_id="US:" + symbol,
            source_name="Alpaca IEX · cotización regular",
            status="reference" if is_open else "closed",
        )
        row = _executable(row, valid, reason)
        if row["manual_available"]:
            row["expires_at"] = min(row["expires_at"], closes)
        rows.append(row)
    return rows


def closed_bars(row, now, *, count=32):
    """Fetch one actual IEX regular-session window, timestamped on receipt."""
    symbol = row.get("market_id")
    if (
        symbol not in STOCKS
        or row.get("market_key") != f"alpaca_iex:{symbol}"
        or row.get("venue") != "alpaca_iex"
    ):
        raise ValueError("Instrumento IEX desconocido")
    headers = _alpaca_headers()
    if not headers:
        return []
    clock, clock_received = _read(ALPACA_CLOCK, headers)
    clock_at = _dated(clock.get("timestamp"))
    close_at = _dated(clock.get("next_close"))
    if (
        clock.get("is_open") is not True
        or not clock_at
        or not close_at
        or not 0 <= clock_received - clock_at < OPEN_SECONDS
        or not 0 <= clock_received - now < OPEN_SECONDS
        or now >= close_at
    ):
        return []
    # All regular US equity sessions close on the same UTC and Eastern date.
    # Map the calendar's local open to the official timestamp for its close.
    session_day = datetime.fromtimestamp(close_at, UTC).date().isoformat()
    cal = _cached(
        ("iex_calendar", session_day),
        86400,
        lambda: _read(
            ALPACA_CALENDAR
            + "?"
            + urlencode({"start": session_day, "end": session_day}),
            headers,
        )[0],
    )
    if len(cal) != 1 or cal[0].get("date") != session_day:
        return []
    local_open = datetime.fromisoformat(session_day + "T" + cal[0]["open"])
    local_close = datetime.fromisoformat(session_day + "T" + cal[0]["close"])
    offset = local_close.replace(tzinfo=UTC).timestamp() - close_at
    opened, closed = close_at - (local_close - local_open).total_seconds(), close_at
    if offset not in (-18000, -14400) or not opened <= now < closed:
        return []
    last_end = int(now) // 300 * 300
    first_start = max(int(opened), last_end - count * 300)
    if last_end - first_start < 32 * 300:
        return []
    url = f"https://data.alpaca.markets/v2/stocks/{symbol}/bars?" + urlencode(
        {
            "timeframe": "5Min",
            "feed": "iex",
            "adjustment": "raw",
            "limit": max(64, count + 1),
            "start": datetime.fromtimestamp(first_start, UTC).isoformat(),
            "end": datetime.fromtimestamp(last_end, UTC).isoformat(),
        }
    )
    payload, received = _read(url, headers)
    if (
        payload.get("symbol") != symbol
        or not now <= received < closed
        or received - now >= OPEN_SECONDS
    ):
        return []
    prices = {}
    for bar in payload.get("bars", []):
        start = _dated(bar.get("t"))
        if start is None or start < first_start or start >= last_end:
            continue
        close = number(bar.get("c"), True)
        if (
            start % 300
            or start in prices
            or not close
            or not number(bar.get("v"), True)
            or not number(bar.get("n"), True)
        ):
            return []
        prices[start] = close
    if sorted(prices) != list(range(first_start, last_end, 300)):
        return []
    return [(int(start) + 300, prices[start], received) for start in sorted(prices)]


def _oanda(symbols):
    account, token = (
        os.environ.get("QUNBIT_OANDA_PRACTICE_ACCOUNT", ""),
        os.environ.get("QUNBIT_OANDA_PRACTICE_TOKEN"),
    )
    if not token or not re.fullmatch(
        r"[0-9]{3}-[0-9]{3}-[0-9]{1,12}-[0-9]{3}", account
    ):
        return []
    base_url = OANDA + account
    headers = {"Authorization": "Bearer " + token}

    def instruments():
        payload, _ = _read(base_url + "/instruments", headers)
        return {
            item["name"]: item
            for item in payload["instruments"]
            if item.get("name") in CFDS
        }

    available = _cached(("oanda_catalog", account), 3600, instruments)
    available = {s: available[s] for s in symbols if s in available}
    if not available:
        return []
    payload, received = _read(
        base_url + "/pricing?" + urlencode({"instruments": ",".join(available)}),
        headers,
    )
    rows = []
    for quote in payload.get("prices", []):
        symbol = quote.get("instrument")
        if symbol not in available:
            continue
        name, kind = CFDS[symbol]
        meta = available[symbol]
        if meta.get("type") not in {"METAL", "CFD"}:
            continue
        at = _dated(quote.get("time"))
        if not at or at > received:
            continue

        def levels(entries):
            result = [
                (number(x.get("price"), True), number(x.get("liquidity"), True))
                for x in entries
            ]
            return [x for x in result if all(x)]

        bids, asks = levels(quote.get("bids", [])), levels(quote.get("asks", []))
        if not bids or not asks:
            continue
        bid, bid_size = max(bids)
        ask, ask_size = min(asks)
        if bid > ask:
            continue
        reason = "El motor de contado no liquida la financiación de los derivados OTC."
        # Financing, margin, futures rolls and settlement are broker-specific.
        # Publishing the official depth does not give the cash ledger a CFD position.
        rows.append(
            _row(
                "oanda_practice",
                symbol,
                symbol.split("_")[0],
                name,
                "USD",
                kind,
                at,
                received,
                OPEN_SECONDS,
                reason,
                bid=bid,
                ask=ask,
                bid_size=bid_size,
                ask_size=ask_size,
                source_name="OANDA v20 Practice",
                venue_tradeable=quote.get("tradeable") is True
                and received - at < OPEN_SECONDS,
                unit="unidad de contrato OTC",
                expires_at=at + OPEN_SECONDS,
            )
        )
    return rows


def snapshot(now):
    """Return original observation times, including historical references."""
    jobs = [(s, 25, lambda s=s: _swiss(s)) for s in ("XAU", "XAG")]
    jobs += [(venue, 3600, lambda v=venue: _taiwan(v)) for venue in TAIWAN]
    jobs += [
        ("treasury", 14400, _treasury),
        ("alphavantage", 14400, _ibm),
        ("alpaca_iex", 15, lambda: _alpaca(STOCKS)),
        ("oanda_practice", 15, lambda: _oanda(CFDS)),
    ]
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        batches = list(pool.map(lambda job: _cached(*job), jobs))
    result = []
    observed = max(now, time.time())
    for rows in batches:
        for row in rows:
            if row["manual_available"] and observed >= row["expires_at"]:
                row = _executable(row, False, "Cotización caducada.")
                row = {**row, "manual_available": False, "status": "stale"}
            result.append(dict(row))
    return result


def depth(row):
    """Re-query the named, allowlisted venue before any paper execution."""
    venue, symbol = row.get("venue"), row.get("market_id")
    if (
        venue != "alpaca_iex"
        or symbol not in STOCKS
        or row.get("market_key") != f"{venue}:{symbol}"
    ):
        raise ValueError("Instrumento sin profundidad operable para esta cartera.")
    rows = _alpaca([symbol])
    if (
        not rows
        or not rows[0]["manual_available"]
        or time.time() >= rows[0]["expires_at"]
    ):
        raise ValueError("No hay profundidad IEX vigente en sesión regular.")
    book = rows[0]
    return {
        **{k: book[k] for k in ("bid", "ask", "bid_size", "ask_size", "received_at")},
        "bid_at": book["source_at"],
        "ask_at": book["source_at"],
    }
