"""Prospective paired observation from the HP's existing paper market feed.

Each planned window starts flat with the same virtual CHF capital. Depth is
consumed only in the shadow calculation. No wallet or QPU API is imported.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from collections import OrderedDict
import logging
from pathlib import Path
import sqlite3
import threading
import time

from paper_trading.model_arbiter import ForwardLedger, METHODS, MIN_BLOCKS, revision
from paper_trading.forward_protocol import MAX_LAG

DAY = 86400
LOG = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paper-paired-observer")
_guard = threading.Lock()
_pending = {}
_next_check = OrderedDict()
_verdicts = OrderedDict()
# Stable record bound for a single HP. Never drop a frozen record on disk.
MAX_PENDING = 48


def schedule(path, event):
    """Offer the most recent quote for a symbol; never wait for disk on the caller."""
    key = (str(path), event["symbol"])
    with _guard:
        # Do not discard a completed forecast for a just-opened native window
        # merely because an earlier observation set the next-check cache.
        if event["quote"]["observed_at"] < _next_check.get(key, 0):
            native=event.get("reference") in ("USD","USDT","EUR")
            if not (native and event.get("forecasts") and 0<=event["quote"]["observed_at"]-event["points"][-1][0]<=MAX_LAG):
                return
        if key in _pending:
            old = _pending[key]
            if event.get("forecasts") or not old.get("forecasts") or old["points"][-1][0] != event["points"][-1][0]:
                _pending[key] = event
            return
        # Keep four places for deadlines (two entries and two settlements).
        if len(_pending) >= MAX_PENDING-(0 if event.get("deadline") else 4):
            LOG.warning("Forward queue saturated, deadline=%s", bool(event.get("deadline")))
            return
        _pending[key] = event
        _executor.submit(_process, key)


def cached_decision(path, symbol, as_of):
    key = (str(path), symbol)
    with _guard:
        item = _verdicts.get(key)
    if item is not None:
        measured, answer = item
        if (0 <= as_of-measured < MAX_LAG and as_of < answer.get("expires_at", float("inf"))
                and answer.get("scope")==symbol and answer.get("revision")==revision()):
            return dict(answer, measured_at=measured)
        return dict(status="abstain", winner=None, scope=symbol,
                    reason_code="clock" if measured>as_of else "expired_or_changed",
                    reason="Caché fuera del plazo, instrumento o revisión.")
    return dict(status="abstain", winner=None, scope=symbol, reason_code="insufficient_sample",
                reason="Sin dictamen prospectivo vigente.")


def _process(key):
    with _guard:
        # One submission per unique key, but dispatch deadlines first. Subsequent
        # callbacks for a coalesced key consume the remaining tasks one by one.
        if not _pending:
            return
        key=min(_pending,key=lambda k:(not _pending[k].get("deadline"),
                _pending[k]["quote"]["observed_at"]))
        event = _pending.pop(key)
    try:
        next_check = observe(Path(key[0]), event)
        stamp = time.time()
        answer = dict(ForwardLedger(key[0]).decision(key[1], stamp),revision=revision())
        with _guard:
            _verdicts[key] = (stamp, answer)
            _verdicts.move_to_end(key)
            if len(_verdicts) > 8192:
                _verdicts.popitem(last=False)
        if next_check is not None:
            with _guard:
                _next_check[key] = min(next_check,stamp+55) if (answer.get("winner") or answer.get("external_learning",{}).get("winner")) else next_check
                _next_check.move_to_end(key)
                if len(_next_check) > 8192:
                    _next_check.popitem(last=False)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        with _guard:
            _verdicts[key]=(time.time(),dict(scope=key[1],revision=revision(),status="abstain",
                                             winner=None,reason_code="technical_error"))
            _verdicts.move_to_end(key)
            if len(_verdicts)>8192:
                _verdicts.popitem(last=False)
            _next_check.pop(key,None)
        LOG.warning("No se registró la comparación prospectiva: %s", type(exc).__name__)


def _fresh(quote, low, high):
    return (0 < quote["bid"] <= quote["ask"] and min(quote["bid_size"], quote["ask_size"]) > 0
            and all(low <= quote[k] <= high for k in ("bid_at","ask_at","observed_at")))


def _gap(db,trial,start,phase,reason,at,detail=None):
    """Append the first witness for each cause. It is never a return or a fill."""
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS forward_events(
            trial TEXT,slot REAL,phase TEXT,reason TEXT,at REAL,detail TEXT,
            PRIMARY KEY(trial,slot,phase,reason))""")
        db.execute("""INSERT OR IGNORE INTO forward_events VALUES(?,?,?,?,?,?)""",
                   (trial,start,phase,reason,at,json.dumps(detail,allow_nan=False,sort_keys=True)))


def observe(path, event, clock=time.time):
    """Schedule, freeze or settle, idempotently against the persistent study."""
    now = clock()
    symbol = event["symbol"]
    points = event["points"]
    if len(points) < 52:
        return
    step = points[-1][0] - points[-2][0]
    if step <= 0 or DAY % step or any(b[0]-a[0] != step for a,b in zip(points,points[1:])):
        return
    bar, close = points[-1]
    quote = event["quote"]
    fresh = _fresh(quote, max(bar, now-MAX_LAG), now)
    if not bar <= now < bar+step or (not fresh and not Path(path).is_file()):
        return
    ledger = ForwardLedger(path, clock)
    with closing(ledger._open()) as db:
        row = db.execute("SELECT id,payload FROM trials WHERE symbol=? ORDER BY rowid DESC LIMIT 1", (symbol,)).fetchone()
        trial, protocol = (row[0], json.loads(row[1])) if row else (None, {})
        if trial and protocol.get("model_revision")==revision() and "family" in protocol:
            for start,end in protocol["blocks"]:
                if bar not in (start,end):
                    continue
                if now-bar>min(MAX_LAG,step/4) or not fresh:
                    recorded=db.execute("""SELECT p.slot,o.slot FROM predictions p
                        LEFT JOIN outcomes o USING(trial,slot) WHERE p.trial=? AND p.slot=?""",
                        (trial,start)).fetchone()
                    if (bar==start and recorded) or (bar==end and (not recorded or recorded[1] is not None)):
                        return
                    reason = ("late_data" if quote["observed_at"]>bar+min(MAX_LAG,step/4)
                              else "late_processing" if now-bar>min(MAX_LAG,step/4)
                              else "quote_unavailable")
                    _gap(db,trial,start,"entry" if bar==start else "exit",reason,now,
                         dict(observed=quote["observed_at"]))
                    return
        if not fresh:
            return
        if (protocol.get("model_revision") != revision() or protocol.get("expires_at",0) <= now
                or (protocol.get("blocks") and bar > protocol["blocks"][-1][1])):
            if event.get("reference")=="EUR":
                return  # historical settlement only
            first = bar + step
            if (first-now) < min(30,step/2):
                first += step
            blocks = [[first+i*DAY, first+i*DAY+step] for i in range(MIN_BLOCKS)]
            if event.get("reference") in ("USD","USDT","EUR"):
                # The HP reserves two exact-market observations per 5-minute
                # window. Excess new registrations are deferred, not fabricated.
                for _ in range(12):
                    overlaps=db.execute("""SELECT count(DISTINCT t.id) FROM trials t
                        JOIN json_each(t.payload,'$.blocks') b
                        WHERE json_extract(t.payload,'$.model_revision')=?
                        AND json_extract(b.value,'$[0]')=?""",(revision(),first)).fetchone()[0]
                    if overlaps<2:break
                    first+=step
                else:return bar+step
                blocks=[[first+i*DAY,first+i*DAY+step] for i in range(MIN_BLOCKS)]
            ledger.register(symbol=symbol, blocks=blocks, period_seconds=step, expires_at=blocks[-1][1]+30*DAY,
                            native=event.get("reference") in ("USD","USDT"))
            return first
        if protocol["period_seconds"] != step:
            return
        due = protocol["blocks"][-1][1] + step
        for start,end in protocol["blocks"]:
            if start > now:
                due = min(due, start)
            if bar == end:
                record = db.execute("""
                    SELECT p.payload FROM predictions p LEFT JOIN outcomes o ON (o.trial=p.trial AND o.slot=p.slot)
                    WHERE p.trial=? AND p.slot=? AND o.trial IS NULL
                """,(trial,start)).fetchone()
                if record and now-end <= min(60, step / 4):
                    due = min(due, now + 1)
                    entry = json.loads(record[0])["evidence"]
                    detail = {}
                    outcomes = _outcomes(entry, quote, event["fee"],exit_cost=event.get("native_cost"),detail=detail)
                    if outcomes is not None:
                        exit_evidence = dict(quote=quote, native_close=close, fee_one_way=event["fee"],
                                             publication_at=bar, received_at=now)
                        if detail:
                            exit_evidence["valuation"] = detail
                            exit_evidence["native_cost"] = event.get("native_cost")
                        if entry.get("learning"):
                            exit_evidence["learning_outcomes"] = _outcomes(dict(entry,targets=entry["learning"]["targets"]),quote,event["fee"],exit_cost=event.get("native_cost"))
                        ledger.settle(trial, start, close/entry["native_close"]-1, outcomes, evidence=exit_evidence)
                    elif "family" in protocol:
                        _gap(db,trial,start,"exit","exit_unavailable",now,
                             dict(valuation=detail,quote=quote,native_cost=event.get("native_cost")))
            if bar == start:
                due = min(due, end)
                if not event.get("forecasts") and now-start <= min(60, step / 4):
                    if "family" in protocol:
                        _gap(db,trial,start,"entry","forecast_unavailable",now)
                    return None
            if bar == start and event.get("forecasts") and now-start <= min(60, step / 4):
                if db.execute("SELECT 1 FROM predictions WHERE trial=? AND slot=?", (trial,start)).fetchone():
                    continue
                if event["trained_through"] > start or event["equity"] <= 0:
                    if "family" in protocol:
                        _gap(db,trial,start,"entry","future_training" if event["trained_through"]>start
                             else "invalid_equity",now)
                    continue
                forecasts = {m:dict(value) for m,value in event["forecasts"].items()}
                targets = dict(event["targets"])
                if protocol.get("calibration"):
                    from paper_trading.hybrid_allocation import _live_weight
                    for method, settings in protocol["calibration"].items():
                        mean = forecasts[method]["predicted_return"] + settings["offset"]
                        forecasts[method]["predicted_return"] = mean
                        halfspread = (quote["ask"]-quote["bid"])/(quote["ask"]+quote["bid"])
                        targets[method] = _live_weight(mean,event["variance"],event["risk_aversion"],
                                                       0.,event["fee"]+halfspread)
                evidence = dict(quote=quote, equity_chf=event["equity"], native_close=close,
                                targets=targets, raw_forecasts=event["forecasts"], fee_one_way=event["fee"],
                                source=event.get("source",""), data_sha256=event["digest"],
                                latency_basis="paired worker observed round trip",
                                costs_basis="fee plus observed two-sided spread; top-of-book depth capped",
                                compute_cost_basis="local CPU; zero marginal provider charge, electricity excluded")
                if event.get("reference") in ("USD","USDT","EUR"):
                    evidence["reference"]=event["reference"]
                    evidence["equity_quote"]=evidence.pop("equity_chf")
                    evidence["native_cost"]=event["native_cost"]
                    evidence["costs_basis"]="Quote currency only unless verified USD accounting and depth are available at both ends"
                if "learning_candidates" in protocol and {"variance","risk_aversion"} <= event.keys():
                    from learning.external_challenger import shadow
                    evidence["learning"] = shadow(protocol["learning_candidates"], close/points[-2][1]-1, event,quote,protocol.get("learning_incumbent"))
                ledger.freeze(trial,start,event["trained_through"],forecasts,evidence=evidence)
        return due


def _outcomes(entry, exit_quote, exit_fee, *, exit_cost=None, detail=None):
    if entry.get("reference") in ("USD","USDT","EUR"):
        return _native_outcomes(entry,exit_quote,exit_fee,exit_cost=exit_cost,detail=detail)
    quote = entry["quote"]
    amount = entry["equity_chf"]
    entry_mid = (quote["bid"] + quote["ask"])/2
    exit_mid = (exit_quote["bid"] + exit_quote["ask"])/2
    result = {}
    for method in entry["targets"]:
        desired = entry["targets"][method] * amount / (quote["ask"]*(1+entry["fee_one_way"]))
        qty = min(desired, quote["ask_size"])
        if qty > exit_quote["bid_size"]:
            # Nothing beyond the displayed bid can establish the liquidation proceeds.
            return None
        result[method] = dict(gross_return=qty*(exit_mid-entry_mid)/amount,
                              spread=qty*(quote["ask"]-entry_mid+exit_mid-exit_quote["bid"])/amount,
                              commission=qty*(quote["ask"]*entry["fee_one_way"] + exit_quote["bid"]*exit_fee)/amount,
                              fill_ratio=qty/desired if desired else 0., slippage=0.,
                              funding=0., compute_cost=0.)
    return result


def _native_outcomes(entry, exit_quote, exit_fee, *, exit_cost=None, detail=None):
    from paper_trading.native_valuation_study import outcomes
    return outcomes(entry, exit_quote, exit_fee, exit_cost=exit_cost, detail=detail)


def due_native_symbols(path,now,limit=3):
    """Prioritize exact prospective entry/exit windows without writing the ledger."""
    path=Path(path)
    if not path.is_file() or limit<=0:return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
            rows=db.execute("""SELECT t.symbol,p.slot IS NULL AS entering,
                json_extract(b.value,CASE WHEN p.slot IS NULL THEN '$[0]' ELSE '$[1]' END) AS due
                FROM trials t JOIN json_each(t.payload,'$.blocks') b
                LEFT JOIN predictions p ON p.trial=t.id AND p.slot=json_extract(b.value,'$[0]')
                LEFT JOIN outcomes o ON o.trial=p.trial AND o.slot=p.slot
                WHERE t.rowid=(SELECT max(t2.rowid) FROM trials t2 WHERE t2.symbol=t.symbol)
                  AND json_extract(t.payload,'$.model_revision')=?
                  AND json_extract(t.payload,'$.registered_at')<=?
                  AND json_extract(t.payload,'$.expires_at')>?
                  AND o.slot IS NULL AND due BETWEEN ?-min(60,json_extract(t.payload,'$.period_seconds')/4.) AND ?+25
                ORDER BY due,t.symbol""",(revision(),now,now,now,now)).fetchall()
            # Preserve one settlement and one entry when a single horizon overlaps.
            groups = [[name for name,entering,_ in rows if entering==kind] for kind in (0,1)]
            order = [g[i] for i in range(max(map(len,groups))) for g in groups if i<len(g)]
            return list(dict.fromkeys(order))[:limit]
    except (sqlite3.Error,OSError,ValueError) as exc:
        LOG.warning("Forward deadlines unavailable: %s",type(exc).__name__)
        return []
