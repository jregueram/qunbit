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
from backend import research_pool as research
from backend import history_pool132 as history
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


def _public_payload(instrument, rows, now, *, explicit_source=None):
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
    return dict(instrument=instrument, source=explicit_source or f"Kraken OHLC, {instrument}/CHF, 5 min",
                end=newest, returns_bp=values)


def offer(directory, now):
    from backend import native_comparisons
    if native_comparisons.enabled(directory):
        return _enqueue_payloads(directory,now,native_comparisons.collect(now))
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
    return _enqueue_payloads(directory,now,payloads)


def _enqueue_payloads(directory,now,payloads):
    if not payloads:
        return
    from backend import pool_resources
    # A completed bar is offered once per instrument, even if older candles arrive later.
    with closing(queue.connect(directory)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = {}
        for raw, in db.execute("""SELECT payload FROM jobs WHERE owner=? AND kind=? AND created>=?""",
                               (POOL,KIND,now-1200)):
            prior = json.loads(raw)
            existing[(prior.get("instrument"),prior.get("end"))] = prior
        frozen = []
        for asset,payload in payloads.items():
            key = (asset,payload["end"])
            if key not in existing:
                job = hashlib.sha256(json.dumps([KIND,payload],sort_keys=True).encode()).hexdigest()[:32]
                queue.enqueue(db,POOL,KIND,payload,ttl=180,job_id=job)
            frozen.append(existing.get(key,payload))
        # A late historical candle must not change the evidence admitted
        # for an already published bar or retroactively create a forecast.
        pool_resources.offer_forecast(db, POOL, frozen, now)


def android_id(owner, device):
    if not isinstance(device,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",device):
        raise Denied(400,"Dispositivo no válido.")
    return "android-" + hashlib.sha256(json.dumps([owner,device]).encode()).hexdigest()


def supported_kinds(profile):
    from backend.pool_resources import DIRECTION
    return [KIND, DIRECTION] if (profile or {}).get("input_token_budget", 0) > 0 else [KIND]


def claim_public(directory, worker, profile, *, android=False):
    from backend import pool_resources as resources
    profile = profile or {}
    from backend.peer_priority119 import mobile_turn, numerical_window
    kinds = supported_kinds(profile)
    if android and profile.get("history_v1") is True:kinds.append(history.KIND)
    if not android and profile.get("research_v1") is True:
        kinds.extend([research.NEWS, history.KIND])
    from scripts import quant_kernel as quant
    grid_enabled = not android and worker.startswith("volunteer-dedicated-") and profile.get("quant_grid_v1") is True
    if grid_enabled:
        kinds.append(quant.KIND)
    from scripts import risk_kernel as lab
    from backend.compute_orchestrator import admit
    lab_enabled = not android and worker.startswith("volunteer-dedicated-") and profile.get("risk_lab_v1") is True
    if lab_enabled:
        kinds.append(lab.KIND)
    def allowed(k,p):
        if not admit(k,p,profile):return False
        if k==lab.KIND:return lab_enabled and lab.admissible(p)
        if k==quant.KIND:return grid_enabled and quant.admissible(p)
        return resources.may_assign(k,p,profile)
    # A GGUF timing sample does not measure integer history-window throughput.
    # Only a negotiated, authenticated pull can request a mobile turn.
    modern=(android and worker.startswith("android-") and profile.get("protocol")==1
            and profile.get("history_v1") is True)
    if android and (profile.get("fresh") is False or (profile.get("telemetry") or {}).get("concurrency")==0):
        mobile_turn(directory,worker,time.time(),remove=True)
        return None
    ahead=mobile_turn(directory,worker,time.time(),mobile=modern)
    job = None
    if lab_enabled and profile.get("lab_first"):
        job = queue.claim(directory,POOL,worker,[lab.KIND],lease=30,admit=allowed,resume=True,exclusive_worker=True)
    job = job or queue.claim(directory, POOL, worker, kinds,
                      lease=LEASE if android else 30, lease_by_kind={resources.DIRECTION: resources.DIRECTION_LEASE, quant.KIND: 60},
                      admit=allowed,
                      # The HP can take an abandoned summary at HANDOFF, even
                      # when the original claimant also had a model installed.
                      admit_window=numerical_window(profile,worker,android,modern,ahead,HANDOFF,LEASE),
                      resume=not android, exclusive_worker=True)
    if job:
        if android:
            mobile_turn(directory,worker,time.time(),remove=True)
        if job["kind"] in (quant.KIND,lab.KIND):
            # The validated research payload contains only normalized public prices.
            pass
        elif job["kind"] == resources.DIRECTION:
            job["payload"] = {"prompt": resources.forecast_prompt(job["payload"])}
        elif job["kind"] == research.NEWS:
            job["payload"] = {"rows":job["payload"]["rows"]}
        elif not android or job["kind"]==history.KIND:
            job["payload"] = {"returns_bp": job["payload"]["returns_bp"]}
        else:
            # Legacy owner clients display the public source and timestamp.
            job["payload"] = {k: job["payload"][k] for k in ("instrument","source","end","returns_bp") if k in job["payload"]}
    return job


def complete_public(directory, worker, key, token, result):
    from backend import pool_resources as resources
    if (not isinstance(key,str) or not re.fullmatch("[0-9a-f]{32}",key)
            or not isinstance(token,str) or not re.fullmatch("[0-9a-f]{64}", token)
            or not isinstance(result,dict) or len(result) > 5):
        raise Denied(400, "Resultado no válido.")
    is_direction = set(result) == {"direction"} and result["direction"] in resources.DIRECTIONS
    is_summary = (set(result) == {"count","minimum_bp","maximum_bp","sum_bp","positive"}
                  and all(type(v) is int and abs(v) <= 320000 for v in result.values()))
    is_history = set(result)=={"starts"} and isinstance(result["starts"],list) and 1<=len(result["starts"])<=5
    extended = set(result) in ({"starts","moments"}, {"articles","similar_pairs","topics"})
    if not (is_summary or is_direction or is_history or extended):
        raise Denied(400, "Resultado no válido.")
    def verify(kind, payload, answer):
        if kind == history.KIND and worker.startswith("android-"):
            # APK 143 submits starts only. Never credit a plausible but suboptimal match.
            return (set(answer)=={"starts"} and history.valid(payload,answer)
                    and answer["starts"]==history.nearest(payload["returns_bp"]))
        if kind == history.KIND and worker.startswith("volunteer-"):
            return research.valid(kind,payload,answer)
        return resources.accepted(kind,payload,answer)
    if not queue.complete(directory,POOL,worker,key,token,result,validate=verify):
        raise Denied(409, "Reserva caducada o resultado incorrecto.")
    return {"accepted": True}


def revoke_public(directory, worker):
    from backend.peer_priority119 import mobile_turn
    mobile_turn(directory,worker,time.time(),remove=True)
    from backend.pool_resources import DIRECTION, DIRECTION_ATTEMPTS
    with closing(queue.connect(directory)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        # Revocation also spends an attempt. Do not bypass the normal lease retry ceiling.
        db.execute("""UPDATE jobs SET state='failed',finished=?,lease_until=NULL
            WHERE owner=? AND kind=? AND worker=? AND state='running' AND attempts>=?""",
            (time.time(),POOL,DIRECTION,worker,DIRECTION_ATTEMPTS))
        db.execute("""UPDATE jobs SET state='queued',worker=NULL,token=NULL,lease_until=NULL
            WHERE owner=? AND kind IN (?,?,?,?) AND worker=? AND state='running'""", (POOL,KIND,DIRECTION,history.KIND,research.NEWS,worker))
        db.execute("""UPDATE jobs SET worker='retired-volunteer',token=NULL WHERE owner=?
            AND kind IN (?,?,?,?) AND worker=?""", (POOL,KIND,DIRECTION,history.KIND,research.NEWS,worker))


def claim_android(directory, owner, device, profile=None):
    return claim_public(directory, android_id(owner, device), profile, android=True)


def accept_android(directory, owner, body):
    if set(body) != {"action","device_id","task_id","token","result"}:
        raise Denied(400, "Resultado incompleto.")
    return complete_public(directory, android_id(owner,body["device_id"]), body["task_id"], body["token"], body["result"])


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
        from backend import pool_resources
        next_offer = 0.
        next_reduction = 0.
        while not self.stopping.is_set():
            try:
                now = time.time()
                history.drain(self.directory,POOL,now)
                research.cover(self.directory, POOL, self.stopping)
                if now >= next_offer:
                    from backend.native_comparisons import enabled
                    next_offer = now+(60 if enabled(self.directory) else 15)
                    try:
                        research.offer_news(self.directory, POOL, now)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        LOG.warning("Resumen público de noticias no disponible.")
                    offer(self.directory,now)
                    with closing(queue.connect(self.directory)) as db, db:
                        db.execute("DELETE FROM jobs WHERE owner=? AND kind IN (?,?,?,?) AND expires<?",
                                   (POOL,KIND,pool_resources.DIRECTION,history.KIND,research.NEWS,now-7*86400))
                complete_on_hp(self.directory)
                if now >= next_reduction:
                    next_reduction = now + 60
                    pool_resources.refresh(self.directory, now)
            except (OSError, sqlite3.Error, ValueError, InvalidOperation):
                LOG.exception("No se pudo completar el resumen de velas públicas.")
            self.stopping.wait(4)

    def close(self):
        self.stopping.set()
        self.join(timeout=5)
