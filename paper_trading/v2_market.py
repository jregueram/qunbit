"""Read-only public CHF books. Every endpoint and asset is selected by this module."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from urllib.request import HTTPRedirectHandler, Request, build_opener

PAIRS = {"BTC": "XBTCHF", "ETH": "ETHCHF", "EUR": "EURCHF", "USD": "USDCHF"}
D = Decimal
SCALE = 100_000_000
BAR_SECONDS = 300
OHLC_SOURCE = "Kraken · OHLC · cierres de cinco minutos en CHF"


def stamp(epoch):
    return datetime.fromtimestamp(epoch, UTC).isoformat()


@dataclass(frozen=True)
class Book:
    bid: Decimal
    ask: Decimal
    bid_size: Decimal
    ask_size: Decimal
    bid_at: float
    ask_at: float
    received_at: float | None = None

    def __post_init__(self):
        import math

        if not all(
            x.is_finite() and 0 < x <= 10**12
            for x in (self.bid, self.ask, self.bid_size, self.ask_size)
        ):
            raise ValueError("Libro inválido")
        times = (self.bid_at, self.ask_at) + (
            () if self.received_at is None else (self.received_at,)
        )
        if self.ask < self.bid or not all(math.isfinite(x) and x >= 0 for x in times):
            raise ValueError("Cotización inválida")

    def current(self, now):
        return (
            now - 60 <= self.bid_at <= now
            and now - 60 <= self.ask_at <= now
            and (self.received_at is None or now - 60 <= self.received_at <= now)
        )

    @property
    def mid(self):
        return (self.bid + self.ask) / 2

    def record(self):
        out = {
            "bid": str(self.bid),
            "ask": str(self.ask),
            "bid_size": str(self.bid_size),
            "ask_size": str(self.ask_size),
            "bid_at": self.bid_at,
            "ask_at": self.ask_at,
        }
        if self.received_at is not None:
            out["received_at"] = self.received_at
        return out


class FixedEndpoint(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("Redirección de fuente no permitida")


class PublicBooks:
    source = "Kraken · libro público L2 en CHF"
    bar_source = OHLC_SOURCE

    def _read(self, endpoint, pair, args):
        url = f"https://api.kraken.com/0/public/{endpoint}?pair={pair}&{args}"
        req = Request(
            url,
            headers={
                "User-Agent": "Qunbit/0.2 (paper research)",
                "Accept": "application/json",
            },
        )
        with build_opener(FixedEndpoint()).open(req, timeout=4) as response:
            data = response.read(400_001)
        if len(data) > 400_000:
            raise ValueError("Respuesta de mercado demasiado grande")
        payload = json.loads(data)
        if payload["error"]:
            raise ValueError("Fuente no disponible")
        return payload["result"][pair]

    def _book(self, asset):
        row = self._read("Depth", PAIRS[asset], "count=1")
        bid, ask = row["bids"][0], row["asks"][0]
        return asset, Book(
            D(bid[0]),
            D(ask[0]),
            D(bid[1]),
            D(ask[1]),
            float(bid[2]),
            float(ask[2]),
            time.time(),
        )

    def snapshot(self):
        # A partial/corrupt snapshot cannot trigger a cross-currency rebalance.
        with ThreadPoolExecutor(max_workers=2) as pool:
            return dict(pool.map(self._book, PAIRS))

    def warmup(self, *, count=32):
        # Kraken documents the final OHLC row as uncommitted. The state sent to
        # advisors contains exclusively prior, completed bars and observed books.
        cutoff = time.time()

        def series(asset):
            rows = self._read("OHLC", PAIRS[asset], f"interval={BAR_SECONDS // 60}")
            values = [
                (int(r[0]) + BAR_SECONDS, str(r[4]))
                for r in rows[:-1][-count:]
                if int(r[0]) + BAR_SECONDS <= cutoff
            ]
            if any(not D(v).is_finite() or D(v) <= 0 for _, v in values):
                raise ValueError("Referencia de arranque inválida")
            return asset, values

        with ThreadPoolExecutor(max_workers=2) as pool:
            return dict(pool.map(series, PAIRS))
