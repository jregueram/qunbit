"""Bounded research-only reader of public Kraken USD spot prints.

Kraken's /market-data/get-recent-trades specifies inclusive since and count
1..1000. Its nanosecond "last" cursor carries more precision than a printed
timestamp. Never reconstruct the cursor from the timestamp or increment it.
Use only from a research worker. This module has no order or wallet interface.
"""
from decimal import Decimal
import http.client
import json
import math
import re
import time
from urllib.parse import urlencode

SYMBOLS = frozenset(("XXBTZUSD", "XETHZUSD", "SOLUSD", "XXRPZUSD"))
COUNT = 1000
MAX_PAGES = 5
MAX_BYTES = 262144
NS = 1_000_000_000
# Near contemporary epochs a binary64 second has a resolution of ~240 ns.
ROUNDING_NS = 1000


class _Invalid(ValueError):
    pass


def _check(condition, code):
    if not condition:
        raise _Invalid(code)


def _unique(items):
    obj = dict(items)
    _check(len(obj) == len(items), "duplicate_key")
    return obj


def _get(symbol, cursor):
    # Fixed host/path, no redirect handling, credentials, cookies or API key.
    query = urlencode({"pair":symbol, "since":cursor, "count":COUNT})
    conn = http.client.HTTPSConnection("api.kraken.com", timeout=3)
    try:
        conn.request("GET", "/0/public/Trades?" + query, headers={"Accept":"application/json"})
        response = conn.getresponse()
        _check(response.status == 200, "http")
        raw = response.read(MAX_BYTES + 1)
        _check(len(raw) <= MAX_BYTES, "oversize")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    finally:
        conn.close()


def _time(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 < value < 10_000_000_000


def _nanos(value):
    return int(Decimal(str(value)) * NS)


def _number(value):
    return (type(value) is str and len(value) <= 48
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) and Decimal(value) > 0)


def _decode(raw, received):
    _check(type(raw) is list and len(raw) == 7, "row")
    price, quantity, stamp, side, kind, flags, trade_id = raw
    _check(_time(stamp) and stamp <= received, "timestamp")
    _check(_number(price) and _number(quantity), "amount")
    _check(side in ("b","s") and kind in ("m","l") and type(flags) is str
           and len(flags) <= 64 and (not flags or flags.isprintable()), "side")
    _check(type(trade_id) is int and 0 < trade_id < 2**63, "trade_id")
    return [float(stamp), price, quantity, side, trade_id]


def read(symbol, after, until):
    """Only return a complete (after, until] interval in ascending exchange order.

    Failure never returns a usable partial sample. A strictly later print must
    witness coverage of the upper boundary. No trade after the boundary is
    exposed. Allow for this confirmation delay when timestamping observations.
    """
    pages = 0
    try:
        _check(type(symbol) is str and symbol in SYMBOLS, "symbol")
        _check(_time(after) and _time(until) and after < until <= time.time()
               and Decimal(str(until))-Decimal(str(after)) <= 300, "interval")
        cursor = _nanos(after)
        seen = {}
        previous = None
        rows = []
        for page in range(MAX_PAGES):
            if page:
                time.sleep(1.05)
            pages += 1
            data = _get(symbol, str(cursor))
            received = time.time()
            _check(type(data) is dict and data.get("error") == [], "provider")
            result = data.get("result")
            _check(type(result) is dict and set(result) == {symbol,"last"}, "identity")
            prints, last = result[symbol], result["last"]
            _check(type(prints) is list and len(prints) <= COUNT, "page")
            _check(prints, "incomplete")
            _check(type(last) is str and re.fullmatch(r"[0-9]{1,20}", last)
                   and int(last) > cursor, "cursor")
            if previous is not None:
                # The first record must overlap the last record of the prior
                # full page. No assumption that trade IDs are consecutive.
                _check(prints[0] == seen[previous[4]], "page_gap")
            for raw in prints:
                row = _decode(raw, received)
                t, _, _, _, trade_id = row
                _check(_nanos(t) >= cursor-ROUNDING_NS, "since")
                if previous is not None:
                    _check(t >= previous[0] and trade_id >= previous[4], "order")
                if trade_id in seen:
                    _check(raw == seen[trade_id], "conflicting_id")
                    continue
                seen[trade_id] = raw
                previous = row
                if after < t <= until:
                    rows.append(row)
            _check(abs(_nanos(previous[0])-int(last)) <= ROUNDING_NS, "cursor_time")
            if previous[0] > until:
                return dict(ok=True, rows=rows, reason=None, pages=pages)
            _check(len(prints) == COUNT, "incomplete")
            cursor = int(last)
        raise _Invalid("page_limit")
    except _Invalid as exc:
        reason = str(exc)
    except (OSError, http.client.HTTPException):
        reason = "transport"
    except (ValueError, ArithmeticError, TypeError, RecursionError):
        reason = "malformed"
    return dict(ok=False, rows=[], reason=reason, pages=pages)

