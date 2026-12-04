"""One bounded set of public Kraken L2 snapshots for portfolio valuation only."""

import json
import re
import time
import zlib
from datetime import datetime
from decimal import Decimal

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from paper_trading.v2_market import Book

URL = "wss://ws.kraken.com/v2"
CATALOG = "https://api.kraken.com/0/public/AssetPairs"
BATCH_LIMIT = 32


def aliases(rows, requested):
    resolved = {}
    v2_names = {"XBT": "BTC", "XDG": "DOGE"}
    for pair, row in rows.items():
        ids = {pair, row.get("altname")} & requested
        ws = row.get("wsname", "")
        if (
            row.get("status") != "online"
            or not ids
            or not re.fullmatch(r"[A-Z0-9]{1,32}/[A-Z0-9]{1,32}", ws)
        ):
            continue
        symbol = "/".join(v2_names.get(s, s) for s in ws.split("/"))
        for key in ids:
            if key in resolved and resolved[key] != symbol:
                raise ValueError("Identidad del mercado ambigua")
            resolved[key] = symbol
    return resolved


def confirmed(item, wanted, received):
    symbol = item["symbol"]
    if symbol not in wanted:
        raise ValueError("Símbolo ajeno al lote")
    raw_time = item["timestamp"]
    if not isinstance(raw_time, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z", raw_time
    ):
        raise ValueError("Sello UTC ausente o inválido")
    exchange = datetime.fromisoformat(raw_time).timestamp()
    if not received - 60 <= exchange <= received + 1:
        raise ValueError("Sello de plaza fuera de la ventana de recepción")
    encoded = []
    levels = {}
    for name in ("asks", "bids"):
        raw = item[name]
        if len(raw) != 10:
            raise ValueError("Profundidad incompleta")
        rows = sorted(
            ((Decimal(x["price"]), Decimal(x["qty"])) for x in raw),
            reverse=(name == "bids"),
        )
        if len({p for p, _ in rows}) != 10:
            raise ValueError("Nivel duplicado")
        frozen = []
        for p, q in rows:
            pair = []
            for n in (p, q):
                if (
                    not n.is_finite()
                    or not 0 < n <= 10**12
                    or abs(n.as_tuple().exponent) > 32
                ):
                    raise ValueError("Nivel de precio o volumen inválido")
                s = format(n, "f")
                pair.append(s)
                encoded.append(s.replace(".", "").lstrip("0"))
            frozen.append(pair)
        levels[name] = frozen
    crc = zlib.crc32("".join(encoded).encode("ascii")) & 0xFFFFFFFF
    if type(item["checksum"]) is not int or crc != item["checksum"]:
        raise ValueError("El checksum de los diez niveles no coincide")
    bid, ask = levels["bids"][0], levels["asks"][0]
    book = Book(
        Decimal(bid[0]),
        Decimal(ask[0]),
        Decimal(bid[1]),
        Decimal(ask[1]),
        exchange,
        exchange,
        received,
    )
    return book, {
        "source": URL,
        "channel": "book",
        "type": "snapshot",
        "symbol": symbol,
        "timestamp": raw_time,
        "received_at": received,
        "checksum": crc,
        "depth": 10,
        "levels": levels,
    }


class KrakenSnapshots:
    def __init__(self):
        self.names = {}
        self.error = None

    def __call__(self, pairs):
        from paper_trading.market_orders import request_json

        pairs = {
            p for p in sorted(pairs)[:BATCH_LIMIT] if re.fullmatch(r"[A-Z0-9]{2,64}", p)
        }
        if not pairs:
            return {}
        self.error = None
        results = {}
        try:
            now = time.time()
            missing = {
                p for p in pairs if p not in self.names or now - self.names[p][0] > 3600
            }
            if missing:
                response = request_json(CATALOG, {"pair": ",".join(sorted(missing))})
                if response["error"]:
                    raise ValueError("Catálogo de Kraken no disponible")
                identifiers = aliases(response["result"], missing)
                self.names.update({p: (now, identifiers.get(p)) for p in missing})
            selected = {p: self.names[p][1] for p in pairs if self.names[p][1]}
            wanted = set(selected.values())
            if not wanted:
                return {}
            deadline = time.monotonic() + 5
            with connect(
                URL,
                open_timeout=3,
                close_timeout=0.3,
                max_size=200000,
                max_queue=64,
                ping_interval=None,
            ) as conn:
                conn.send(
                    json.dumps(
                        {
                            "method": "subscribe",
                            "params": {
                                "channel": "book",
                                "depth": 10,
                                "snapshot": True,
                                "symbol": sorted(wanted),
                            },
                        }
                    )
                )
                for _ in range(160):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or len(results) == len(wanted):
                        break
                    try:
                        raw = conn.recv(timeout=remaining)
                    except TimeoutError:
                        break
                    received = time.time()
                    message = json.loads(raw, parse_float=Decimal)
                    if (
                        message.get("channel") != "book"
                        or message.get("type") != "snapshot"
                    ):
                        continue
                    for item in message["data"]:
                        if (
                            item.get("symbol") not in wanted
                            or item["symbol"] in results
                        ):
                            continue
                        try:
                            results[item["symbol"]] = confirmed(item, wanted, received)
                        except (
                            ValueError,
                            TypeError,
                            KeyError,
                            ArithmeticError,
                        ) as err:
                            self.error = str(err)
            # A common *actual* valuation can wait briefly for small differences between clocks.
            # Final selection independently rejects every exchange time still later than that valuation.
            wait = max((b.bid_at for b, _ in results.values()), default=0) - time.time()
            if 0 < wait <= 1:
                time.sleep(wait + 0.005)
            return {
                p: (results[s][0], {**results[s][1], "rest_pair": p})
                for p, s in selected.items()
                if s in results
            }
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            WebSocketException,
        ) as err:
            self.error = type(err).__name__
            return {}
