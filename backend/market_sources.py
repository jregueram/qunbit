"""Batch public spot data. Asset IDs and symbols always come from the venue's catalogue."""

import gzip
import json
import math
import re
import time
from email.utils import parsedate_to_datetime
from urllib.request import Request, build_opener

from paper_trading.v2_market import FixedEndpoint
from paper_trading.entry_fees import catalog_fee

URLS = {
    "kraken": (
        "https://api.kraken.com/0/public/AssetPairs",
        "https://api.kraken.com/0/public/Ticker",
    ),
    "gate": (
        "https://api.gateio.ws/api/v4/spot/currency_pairs",
        "https://api.gateio.ws/api/v4/spot/tickers",
    ),
    "mexc": (
        "https://api.mexc.com/api/v3/exchangeInfo",
        "https://api.mexc.com/api/v3/ticker/24hr",
    ),
}
QUOTES = {
    "kraken": ("CHF", "USD", "USDT", "USDC", "EUR"),
    "gate": ("USDT", "USDC"),
    "mexc": ("USDT", "USDC"),
}
ALIASES = {"XBT": "BTC", "XDG": "DOGE"}
MEMES = {
    ("kraken", "DOGE"),
    ("gate", "DOGE"),
    ("mexc", "DOGE"),
    ("kraken", "SHIB"),
    ("gate", "SHIB"),
    ("mexc", "SHIB"),
    ("kraken", "PEPE"),
    ("gate", "PEPE"),
    ("mexc", "PEPE"),
    ("kraken", "BONK"),
    ("gate", "BONK"),
    ("mexc", "BONK"),
}
MAX_BYTES = 8_000_000


def fetch(url):
    if not any(url in endpoints for endpoints in URLS.values()):
        raise ValueError("Fuente no reconocida")
    req = Request(
        url,
        headers={
            "User-Agent": "Qunbit/0.2 public spot research",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    with build_opener(FixedEndpoint()).open(req, timeout=9) as res:
        received = res.read(MAX_BYTES + 1)
        if len(received) > MAX_BYTES:
            raise ValueError("Lote demasiado grande")
        # Bound decoded bytes as well as over-the-wire bytes.
        if res.headers.get("Content-Encoding", "").lower() == "gzip":
            import io

            with gzip.GzipFile(fileobj=io.BytesIO(received)) as stream:
                raw = stream.read(MAX_BYTES + 1)
        else:
            raw = received
        if len(raw) > MAX_BYTES:
            raise ValueError("Lote descomprimido demasiado grande")
        dated = parsedate_to_datetime(res.headers["Date"]).timestamp()
    return json.loads(raw), dated, time.time(), len(received)


def number(raw, positive=False):
    try:
        result = float(raw)
    except TypeError, ValueError, OverflowError:
        return None
    return result if math.isfinite(result) and (not positive or result > 0) else None


def lot_rules(venue, item):
    def decimal_text(raw):
        return str(raw) if number(raw, True) is not None else None

    places = item.get(
        {
            "gate": "amount_precision",
            "kraken": "lot_decimals",
            "mexc": "baseAssetPrecision",
        }.get(venue)
    )
    step = (
        "1"
        if type(places) is int and places == 0
        else "0." + "0" * (places - 1) + "1"
        if type(places) is int and 0 < places <= 16
        else None
    )
    if venue == "kraken":
        minimum, total = item.get("ordermin"), item.get("costmin")
    elif venue == "gate":
        minimum, total = item.get("min_base_amount"), item.get("min_quote_amount")
    else:
        lots = {
            f.get("filterType"): f
            for f in item.get("filters", [])
            if number(f.get("stepSize"), True) is not None
        }
        lot = lots.get("MARKET_LOT_SIZE") or lots.get("LOT_SIZE") or {}
        step = decimal_text(lot.get("stepSize")) or step
        # MEXC publishes base precision and minimum quantity independently.
        # If the venue explicitly publishes zero, one decimal increment is
        # the smallest positive quantity. A missing minimum stays unknown.
        minimum = lot.get("minQty")
        if minimum is None:
            minimum = item.get("baseSizePrecision")
        if number(minimum) == 0:
            minimum = step
        total = item.get("quoteAmountPrecisionMarket")
    return dict(
        quantity_step=step,
        min_quantity=decimal_text(minimum),
        min_quote=decimal_text(total),
    )


def catalogue(venue, payload):
    rows = {}
    if venue == "kraken":
        if payload.get("error"):
            raise ValueError("Kraken indicó un error")
        stream = payload["result"].items()
    elif venue == "gate":
        stream = ((r["id"], r) for r in payload)
    else:
        stream = ((r["symbol"], r) for r in payload["symbols"])
    for market_id, item in stream:
        if venue == "kraken":
            names = item.get("wsname", "").split("/")
            if item.get("status") != "online" or len(names) != 2:
                continue
            base, quote = names
            base = ALIASES.get(base, base)
            name = base
        elif venue == "gate":
            if item.get("trade_status") != "tradable" or item.get("type") != "normal":
                continue
            base, quote = item["base"], item["quote"]
            name = item.get("base_name") or base
        else:
            if (
                item.get("status") != "1"
                or not item.get("isSpotTradingAllowed")
                or item.get("tradeSideType") != 1
            ):
                continue
            base, quote = item["baseAsset"], item["quoteAsset"]
            name = item.get("fullName") or base
        if (
            quote not in QUOTES[venue]
            or not base
            or len(base) > 48
            or not all(c.isalnum() or c in "._-" for c in base)
            or len(market_id) > 100
            or re.search(r"[235][LS]$", base)
        ):
            continue
        kind = "crypto"
        if base in ("USD", "EUR", "GBP", "CHF", "CAD", "JPY", "AUD"):
            kind = "fiat"
        elif (venue, base) in MEMES:
            kind = "meme"
        elif base in ("USDT", "USDC", "DAI"):
            kind = "stablecoin"
        elif base in ("PAXG", "XAUT"):
            kind = "gold_token"
        elif "Tokenized Stocks" in item.get("conceptPlates", []):
            kind = "tokenized_equity"
        rows[market_id] = dict(
            venue=venue,
            market_id=market_id,
            market_key=venue + ":" + market_id,
            base=base,
            quote=quote,
            name=name,
            asset_class=kind,
            catalog_fee_bps=catalog_fee(venue, item),
            wsname=item.get("wsname"),
            altname=item.get("altname"),
            **lot_rules(venue, item),
        )
    if not rows:
        raise ValueError("Catálogo sin instrumentos admitidos")
    return rows


def quotes(venue, payload, meta):
    if venue == "kraken":
        if payload.get("error"):
            raise ValueError("Kraken indicó un error")
        stream = payload["result"].items()
    else:
        key = "currency_pair" if venue == "gate" else "symbol"
        stream = ((r[key], r) for r in payload)
    result = {}
    for symbol, r in stream:
        if symbol not in meta:
            continue
        if venue == "kraken":
            ask, bid, last = r["a"][0], r["b"][0], r["c"][0]
            ask_size, bid_size = r["a"][2], r["b"][2]
            vwap, volume = number(r["p"][1], True), number(r["v"][1])
            volume = vwap * volume if vwap and volume is not None else None
            change = None  # 'o' is today's UTC open, not the rolling 24-hour open.
        elif venue == "gate":
            ask, bid, last = r.get("lowest_ask"), r.get("highest_bid"), r.get("last")
            ask_size, bid_size = r.get("lowest_size"), r.get("highest_size")
            volume, change = (
                number(r.get("quote_volume")),
                number(r.get("change_percentage")),
            )
        else:
            ask, bid, last = r.get("askPrice"), r.get("bidPrice"), r.get("lastPrice")
            ask_size, bid_size = r.get("askQty"), r.get("bidQty")
            close, opening = number(last, True), number(r.get("openPrice"), True)
            change = 100 * (close / opening - 1) if close and opening else None
            volume = number(r.get("quoteVolume"))
        result[symbol] = {
            **meta[symbol],
            "bid": number(bid, True),
            "ask": number(ask, True),
            "last": number(last, True),
            "bid_size": number(bid_size, True),
            "ask_size": number(ask_size, True),
            "quote_volume_24h": volume if volume is not None and volume >= 0 else None,
            "change_24h_pct": change,
        }
    if not result:
        raise ValueError("Lote sin coincidencias con su catálogo")
    return result
