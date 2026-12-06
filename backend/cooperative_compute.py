"""Optional, owner-authenticated Android work on public Kraken candles; the HP covers idle jobs."""

from contextlib import closing
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time

from backend.identity import Denied
from engines.inference import compute_queue as queue

KIND = "public_return_summary_v1"
POOL = "public-kraken-btc"
HANDOFF = 18
LEASE = 12
SOURCE = "Kraken OHLC, BTC/CHF, 5 min"
LOG = logging.getLogger(__name__)


def summarize(values):
    return dict(count=len(values), minimum_bp=min(values), maximum_bp=max(values),
                sum_bp=sum(values), positive=sum(x > 0 for x in values))


def valid_result(kind, payload, result):
    values = payload.get("returns_bp", [])
    return (kind == KIND and isinstance(values, list) and 1 <= len(values) <= 32
            and all(type(v) is int and abs(v) <= 10000 for v in values)
            and isinstance(result, dict) and all(type(v) is int for v in result.values())
            and result == summarize(values))


def _public_payload(instrument, rows, now):
    if len(rows) < 2 or now - rows[0][0] > 900:
        return None
    newest, _, source = rows[0]
    prices = []
    for end, raw, origin in rows:
        if end != newest - 300*len(prices) or origin != source:
            break
        try:
            price = Decimal(str(raw))
            if not price.is_finite() or price <= 0:
                return None
        except InvalidOperation:
            return None
        prices.append(price)
        if len(prices)==33:
            break
    prices.reverse()
    values = [int(((b/a - 1) * 10000).to_integral_value()) for a,b in zip(prices,prices[1:])]
    if not values or any(abs(v)>10000 for v in values):
        return None
    return dict(instrument=instrument, source=f"Kraken OHLC, {instrument}/CHF, 5 min",
                end=newest, returns_bp=values)


def offer(directory, now):
    from paper_trading.v2_market import PAIRS

    path = Path(directory) / "paper_v2.sqlite3"
    if not path.is_file():
        return
    by_source = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategy_bars'").fetchone():
            return
        rows = db.execute("""SELECT asset,closed_at,price,source FROM strategy_bars
            WHERE source LIKE 'Kraken%OHLC%CHF%' AND closed_at BETWEEN ? AND ?
            AND known_at BETWEEN closed_at AND ? ORDER BY closed_at DESC,source,asset""",
            (now-900-32*300,now,now))
        for asset, end, price, source in rows:
            if asset in PAIRS:
                by_source.setdefault((asset,source),[]).append((end,price,source))
    payloads = {}
    for (asset,_), rows in by_source.items():
        payload = _public_payload(asset,rows,now)
        if payload and (asset not in payloads or payload["end"]>payloads[asset]["end"]):
            payloads[asset] = payload
    if not payloads:
        return
    # A completed bar is offered once per instrument, even if older candles arrive later.
    with closing(queue.connect(directory)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = set(map(tuple,db.execute("""SELECT json_extract(payload,'$.instrument'),
            json_extract(payload,'$.end') FROM jobs
            WHERE owner=? AND kind=? AND created>=?""",(POOL,KIND,now-1200))))
        for asset,payload in payloads.items():
            if (asset,payload["end"]) in existing:
                continue
            job = hashlib.sha256(json.dumps([KIND,payload],sort_keys=True).encode()).hexdigest()[:32]
            queue.enqueue(db,POOL,KIND,payload,ttl=180,job_id=job)


def android_id(owner, device):
    if not isinstance(device,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",device):
        raise Denied(400,"Dispositivo no válido.")
    return "android-" + hashlib.sha256(json.dumps([owner,device]).encode()).hexdigest()


def claim_android(directory, owner, device):
    return queue.claim(directory, POOL, android_id(owner,device), [KIND], lease=LEASE, max_age=HANDOFF)


def accept_android(directory, owner, body):
    if set(body) != {"action","device_id","task_id","token","result"}:
        raise Denied(400, "Resultado incompleto.")
    worker = android_id(owner,body["device_id"])
    key, token, result = body["task_id"], body["token"], body["result"]
    if (not isinstance(key,str) or not re.fullmatch("[0-9a-f]{32}",key)
            or not isinstance(token,str) or not re.fullmatch("[0-9a-f]{64}",token)
            or not isinstance(result,dict) or set(result) != {"count","minimum_bp","maximum_bp","sum_bp","positive"}
            or any(type(value) is not int or abs(value) > 320000 for value in result.values())):
        raise Denied(400,"Resultado no válido.")
    if not queue.complete(directory,POOL,worker,key,token,result,validate=valid_result):
        raise Denied(409,"Reserva caducada o resultado incorrecto.")
    return {"accepted": True}


def complete_on_hp(directory):
    job = queue.claim(directory,POOL,"hp",[KIND],lease=LEASE,min_age=HANDOFF)
    if not job:
        return False
    result = summarize(job["payload"]["returns_bp"])
    return queue.complete(directory,POOL,"hp",job["id"],job["token"],result,validate=valid_result)


def latest(directory):
    path = Path(directory)/queue.FILE
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
            row = db.execute("""SELECT payload,result,worker,finished FROM jobs WHERE owner=? AND kind=?
              AND state='completed' ORDER BY created DESC,finished DESC LIMIT 1""",(POOL,KIND)).fetchone()
        if row:
            payload,result,worker = json.loads(row[0]),json.loads(row[1]),row[2]
            if valid_result(KIND,payload,result):
                return dict(instrument=payload["instrument"], source=payload["source"], end=payload["end"],
                            worker=("HP" if worker=="hp" else "Voluntario" if str(worker).startswith(("volunteer-", "retired-volunteer")) else "Android"), finished=row[3], **result)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        LOG.warning("No se pudo leer el resumen cooperativo.")
    return None


class Worker(threading.Thread):
    def __init__(self, directory):
        super().__init__(name="qunbit-public-compute",daemon=True)
        self.directory = Path(directory)
        self.stopping = threading.Event()

    def run(self):
        next_offer = 0.
        while not self.stopping.is_set():
            try:
                now = time.time()
                if now >= next_offer:
                    next_offer = now+15
                    offer(self.directory,now)
                    with closing(queue.connect(self.directory)) as db, db:
                        db.execute("DELETE FROM jobs WHERE owner=? AND kind=? AND expires<?",
                                   (POOL,KIND,now-7*86400))
                complete_on_hp(self.directory)
            except (OSError, sqlite3.Error, ValueError, InvalidOperation):
                LOG.exception("No se pudo completar el resumen de velas públicas.")
            self.stopping.wait(4)

    def close(self):
        self.stopping.set()
        self.join(timeout=5)
