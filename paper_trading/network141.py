"""Short-lived public book transport and bounded HP-local route observations."""
from collections import deque
from http.client import HTTPSConnection, HTTPException
import json
from statistics import median
from threading import Lock
from queue import Empty, Full, LifoQueue
from time import monotonic
from urllib.parse import urlencode
from urllib.request import getproxies

_pool = LifoQueue(4)
_lock = Lock()
_samples = {}
_CRYPTO = {"gate", "mexc", "kraken"}


def gate_book(symbol, fallback):
    params = {"currency_pair": symbol, "limit": 20}
    path = "/api/v4/spot/order_book"
    if getproxies().get("https"):
        return fallback("https://api.gateio.ws" + path, params)
    try:
        conn, last = _pool.get_nowait()
        _pool.task_done()
    except Empty:
        conn, last = None, 0
    warm = conn is not None and monotonic() - last < 12
    if not warm:
        if conn:
            conn.close()
        conn = HTTPSConnection("api.gateio.ws", timeout=4)
    returned = False
    try:
        conn.request("GET", path + "?" + urlencode(params),
                     headers={"Accept": "application/json", "User-Agent": "Qunbit/1.0 paper terminal"})
        with conn.getresponse() as res:
            if res.status != 200:
                raise OSError("Gate HTTP %d" % res.status)
            raw = res.read(750001)
            if len(raw) > 750000:
                raise ValueError("oversized book")
            data = json.loads(raw)
        if conn.sock is not None and res.isclosed():
            try:
                _pool.put_nowait((conn, monotonic()))
                returned = True
            except Full:
                pass
        return data
    except HTTPException as exc:
        raise OSError("Gate transport") from exc
    finally:
        if not returned:
            conn.close()


def record(venue, duration, ok):
    _record(venue, duration, ok, False)


def record_stale(venue, duration):
    """A dated REST reply failed freshness. Still a failure for all trading users."""
    _record(venue, duration, False, True)


def _record(venue, duration, ok, stale):
    if venue in _CRYPTO:
        with _lock:
            _samples.setdefault(venue, deque(maxlen=32)).append((monotonic(), duration, ok, stale))


def only_stale(venue, observed):
    """Shadow admission only. Unknown, mixed and slow failure windows remain blocked."""
    with _lock:
        now = monotonic()
        data = [v for v in _samples.get(venue, ()) if 0 <= now-v[0] < 180]
    if len(data) < 4 or len(data) != observed["n"] or observed["failures"] < 2:
        return False
    # Require two recent successful REST books, no transport / unknown error,
    # and a fast response on each of the last four attempts.
    return (sum(stale for _,_,_,stale in data) == observed["failures"]
            and all(ok or stale for _,_,ok,stale in data)
            and sum(ok and now-at <= 60 for at,_,ok,_ in data) >= 2
            and all(0 <= duration < .5 for _,duration,_,_ in data[-4:]))


def profile(venue):
    with _lock:
        data = [(t, ok) for at, t, ok, _ in _samples.get(venue, ()) if monotonic()-at < 180]
    values = [t for t, ok in data if ok]
    typical = median(values) if values else 0
    jitter = median([abs(a-b) for a,b in zip(values, values[1:])]) if len(values)>1 else 0
    fails = len(data)-len(values)
    delay = min(4, typical+jitter+fails/max(1,len(data))) if len(data)>=4 else 0
    return dict(n=len(data), failures=fails, median_ms=round(1000*typical,2),
                jitter_ms=round(1000*jitter,2), reserve_s=round(delay,4))


def prioritize(rows, pinned, cache, now):
    """Only swap comparable free slots. Book depth and spread expire in 4s."""
    from paper_trading.entry_fees import entry_reserve
    keys = list(rows)
    groups = {}
    for i, (key,row) in enumerate(rows.items()):
        if (key not in pinned and row and row.get("manual_available")
                and row.get("venue") in _CRYPTO and row.get("base") and row.get("quote")):
            groups.setdefault((row["base"],row["quote"]), []).append(i)

    def score(key):
        row = rows[key]
        cost = 2 * float(entry_reserve(row, settlement=row["quote"])[0][0])
        penalty = profile(row["venue"])["reserve_s"]
        book = cache.get(key)
        if not comparable:
            return cost + penalty, 0
        ask, bid = book.asks[0], book.bids[0]
        return (cost + penalty + 10000*float((ask.price-bid.price)/ask.price),
                -float(min(ask.quantity,bid.quantity)*bid.price))

    for slots in groups.values():
        if len(slots)>1:
            candidates = [keys[i] for i in slots]
            comparable = all(cache.get(k) is not None and 0 <= now-cache[k].received <= 4 for k in candidates)
            for i,k in zip(slots, sorted(candidates,key=score)):
                keys[i] = k
    return {k:rows[k] for k in keys}


def entry_budget(venue):
    # Reserve time inside the native 60-second ceiling. No ledger adjustment.
    return 60 - profile(venue)["reserve_s"]
