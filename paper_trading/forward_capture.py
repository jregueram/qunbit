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
        if event["quote"]["observed_at"] < _next_check.get(key, 0):
            return
        if key in _pending:
            old = _pending[key]
            if event.get("forecasts") or not old.get("forecasts") or old["points"][-1][0] != event["points"][-1][0]:
                _pending[key] = event
            return
        if len(_pending) >= MAX_PENDING:
            return
        _pending[key] = event
        _executor.submit(_process, key)


def cached_decision(path, symbol, as_of):
    key = (str(path), symbol)
    with _guard:
        item = _verdicts.get(key)
    if item is not None:
        measured, answer = item
        if measured <= as_of < answer.get("expires_at", float("inf")):
            if answer.get("external_learning",{}).get("winner") and as_of-measured>=60:
                return dict(answer,external_learning={})
            return dict(answer)
    return dict(status="abstain", winner=None, scope=symbol, reason="Sin dictamen prospectivo vigente.")


def _process(key):
    with _guard:
        event = _pending.pop(key)
    try:
        next_check = observe(Path(key[0]), event)
        stamp = time.time()
        answer = ForwardLedger(key[0]).decision(key[1], stamp)
        with _guard:
            _verdicts[key] = (stamp, answer)
            _verdicts.move_to_end(key)
            if len(_verdicts) > 8192:
                _verdicts.popitem(last=False)
        if next_check is not None:
            with _guard:
                _next_check[key] = min(next_check,stamp+55) if answer.get("external_learning",{}).get("winner") else next_check
                _next_check.move_to_end(key)
                if len(_next_check) > 8192:
                    _next_check.popitem(last=False)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        LOG.warning("No se registró la comparación prospectiva: %s", type(exc).__name__)


def _fresh(quote, low, high):
    return (0 < quote["bid"] <= quote["ask"] and min(quote["bid_size"], quote["ask_size"]) > 0
            and all(low <= quote[k] <= high for k in ("bid_at","ask_at","observed_at")))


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
    if not bar <= now < bar+step or not _fresh(quote, max(bar, now-60), now):
        return
    ledger = ForwardLedger(path, clock)
    with closing(ledger._open()) as db:
        row = db.execute("SELECT id,payload FROM trials WHERE symbol=? ORDER BY rowid DESC LIMIT 1", (symbol,)).fetchone()
        trial, protocol = (row[0], json.loads(row[1])) if row else (None, {})
        if (protocol.get("model_revision") != revision() or protocol.get("expires_at",0) <= now
                or (protocol.get("blocks") and bar > protocol["blocks"][-1][1])):
            first = bar + step
            if (first-now) < min(30,step/2):
                first += step
            blocks = [[first+i*DAY, first+i*DAY+step] for i in range(MIN_BLOCKS)]
            ledger.register(symbol=symbol, blocks=blocks, period_seconds=step, expires_at=blocks[-1][1]+30*DAY)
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
                    outcomes = _outcomes(entry, quote, event["fee"])
                    if outcomes is not None:
                        exit_evidence = dict(quote=quote, native_close=close, fee_one_way=event["fee"],
                                             publication_at=bar, received_at=now)
                        if entry.get("learning"):
                            exit_evidence["learning_outcomes"] = _outcomes(dict(entry,targets=entry["learning"]["targets"]),quote,event["fee"])
                        ledger.settle(trial, start, close/entry["native_close"]-1, outcomes, evidence=exit_evidence)
            if bar == start:
                due = min(due, end)
                if not event.get("forecasts") and now-start <= min(60, step / 4):
                    return None
            if bar == start and event.get("forecasts") and now-start <= min(60, step / 4):
                if db.execute("SELECT 1 FROM predictions WHERE trial=? AND slot=?", (trial,start)).fetchone():
                    continue
                if event["trained_through"] > start or event["equity"] <= 0:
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
                if "learning_candidates" in protocol and {"variance","risk_aversion"} <= event.keys():
                    from learning.external_challenger import shadow
                    evidence["learning"] = shadow(protocol["learning_candidates"], close/points[-2][1]-1, event,quote,protocol.get("learning_incumbent"))
                ledger.freeze(trial,start,event["trained_through"],forecasts,evidence=evidence)
        return due


def _outcomes(entry, exit_quote, exit_fee):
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
