"""Read-only hybrid forecasts in the isolated scientific Python environment."""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sqlite3
import threading
import time
from datetime import datetime
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from engines.inference.host_capacity import FORECAST_WORKERS

ROOT = Path(__file__).resolve().parents[1]
_pool = ThreadPoolExecutor(max_workers=FORECAST_WORKERS, thread_name_prefix="hybrid-forecast")
_lock = threading.Lock()
_jobs = OrderedDict()


def _scientific_environment():
    # The numerical process uses no broker or quantum provider credentials.
    names = ("SystemRoot", "WINDIR", "TEMP", "TMP", "PATH", "LOCALAPPDATA")
    environment = {name: os.environ[name] for name in names if name in os.environ}
    environment.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    return environment


def _forecast(request):
    binary = os.environ.get("QUNBIT_HYBRID_PYTHON") or ROOT / ".venv-hybrid/Scripts/python.exe"
    from paper_trading.scientific_worker import current_worker
    start = time.perf_counter()
    answer = current_worker().forecast(
        [str(binary), "-I", str(ROOT / "extensions/hybrid/forecast_worker.py"), "--stream"],
        _scientific_environment(), request,
    )
    return dict(answer, paired_latency_ms=(time.perf_counter()-start)*1000)


def _live_weight(mean, variance, risk_aversion, previous, cost):
    """Exact one-asset optimum for the extension's quadratic loss plus turnover."""
    curvature = 2 * risk_aversion * variance
    marginal = mean - curvature * previous
    if abs(marginal) <= cost:
        return previous
    if curvature == 0:
        return float(marginal > 0)
    offset = math.copysign(cost, marginal)
    return min(1., max(0., (mean - offset) / curvature))


MAX_PENDING_FORECASTS = 8  # One full owner batch, including the running job.


def _job(request,key,priority=None):
    from paper_trading.model_arbiter import revision
    key=(revision(),key)
    with _lock:
        job=_jobs.get(key)
        if job is not None:
            _jobs[key]=_jobs.pop(key)
            return job
        reserved={"scan":2,"window":1}.get(priority,0)
        if sum(not f.done() for f in _jobs.values())>=max(1,MAX_PENDING_FORECASTS-reserved):return None
        if len(_jobs)>=128:
            del _jobs[next(k for k,f in _jobs.items() if f.done())]
        job=_jobs[key]=_pool.submit(_forecast,request)
        return job

def prefetch(symbol,bars,as_of,*,priority=None):
    """Warm the exact scientific request during OHLC/committee preparation.
    The pool analyses prices only and never receives a trading capability.
    """
    series=list(bars)[-142:]
    if len(series)<52 or not math.isfinite(as_of):return "invalid"
    if not all(isinstance(row,(tuple,list)) and len(row)==3 and
            all(type(v) in (float,int) and math.isfinite(v) for v in row) and
            0<row[1] and row[0]<=row[2]<=as_of for row in series):return "invalid"
    points=[(float(t),float(price)) for t,price,known in series]
    if not 0<=as_of-points[-1][0]<330 or any(b[0]-a[0]!=300 for a,b in zip(points,points[1:])):
        from paper_trading.native_iex import history
        if not symbol.startswith("alpaca_iex:") or tuple(series)!=history(symbol.split(":",1)[1],as_of):
            return "invalid"
    request=dict(symbol=symbol,points=points)
    key=hashlib.sha256(json.dumps(request,allow_nan=False).encode()).hexdigest()
    job=_job(request,key,priority)
    return "capacity" if job is None else "ready" if job.done() else "pending"

def propose(*, symbol, closes, as_of, position_fraction, cash_fraction,
            spread_fraction, fee_fraction, committee, side, arbiter_path=None, capture_quote=None):
    """Allocate the asset/cash sleeve. All other positions keep their capital."""
    result = {"target_fraction": None, "method": "ridge_pqfm_cpu", "physical_qpu": False}
    points = list(closes)[-142:]
    if len(points) < 52:
        return dict(result, reason="Histórico insuficiente para entrenar con etiquetas maduras.")
    if not all(math.isfinite(t) and t <= as_of and math.isfinite(p) and p > 0
               for t, p in points) or any(b[0] <= a[0] for a, b in zip(points, points[1:])):
        return dict(result, reason="Serie sin orden temporal válido.")
    if not all(math.isfinite(x) and 0 <= x <= 1 for x in
               (position_fraction, cash_fraction, spread_fraction, fee_fraction)):
        return dict(result, reason="Valoración o costes fuera de rango.")
    sleeve = cash_fraction + position_fraction
    if not 0 < sleeve <= 1.00000001:
        return dict(result, reason="Sin capital asignable en esta cartera.")
    request = dict(symbol=symbol, points=points)
    key = hashlib.sha256(json.dumps(request, allow_nan=False).encode()).hexdigest()
    event = None
    if arbiter_path and capture_quote is not None:
        from paper_trading.forward_capture import schedule
        event = dict(symbol=symbol, points=points, quote=capture_quote["book"],
                     equity=capture_quote["equity"], fee=fee_fraction, digest=key,
                     source=capture_quote["source"])
        from learning.public_signals import schedule as schedule_signals
        from pathlib import Path
        reference=capture_quote.get("reference")
        if reference in ("USD","USDT","EUR"):
            event["reference"]=reference
            event["native_cost"]=capture_quote["native_cost"]
            event["deadline"]=bool(capture_quote.get("deadline"))
        else:
            schedule_signals(Path(arbiter_path).with_name('public-learning.sqlite3'),event)
        schedule(arbiter_path, event)
    priority = (capture_quote or {}).get("priority")
    job=_job(request,key,priority)
    if job is None:return dict(result,reason="Analizador ocupado con otras series fechadas.")
    if not job.done():
        if event is not None:
            # One callback per forecast job and destination (not per scan).
            marker=(str(arbiter_path),symbol)
            with _lock:
                seen=getattr(job,"_qunbit_capture_keys",set())
                attach=marker not in seen
                if attach:
                    seen.add(marker);job._qunbit_capture_keys=seen
            if attach:
                job.add_done_callback(lambda completed: offer_completed(arbiter_path,event,completed))
        return dict(result, reason="Calculando la propuesta híbrida.")
    try:
        prediction = job.result()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        from paper_trading.model_arbiter import revision
        cache_key=(revision(),key)
        with _lock:
            if _jobs.get(cache_key) is job:
                del _jobs[cache_key]
        return dict(result, reason="Analizador híbrido no disponible.", error=type(error).__name__)
    from paper_trading.model_arbiter import ForwardLedger, METHODS
    if event is not None and "paired_latency_ms" in prediction:
        f = prediction["forecast"]
        if all(field in f for field in METHODS.values()) and f.get("last_training_label_at"):
            forecasts = {m: {"predicted_return": f[field], "latency_ms": prediction["paired_latency_ms"]}
                         for m, field in METHODS.items()}
            targets = {m: _live_weight(f[field], prediction["variance"], prediction["risk_aversion"],
                                       0., fee_fraction + spread_fraction/2) for m, field in METHODS.items()}
            schedule(arbiter_path, dict(event, forecasts=forecasts, targets=targets,
                                        variance=prediction["variance"],risk_aversion=prediction["risk_aversion"],
                                        trained_through=datetime.fromisoformat(f["last_training_label_at"]).timestamp()))
    audit = dict(status="abstain", winner=None, reason="Sin registro prospectivo emparejado.")
    if event is not None:
        from paper_trading.forward_capture import cached_decision
        audit = cached_decision(arbiter_path, symbol, as_of)
    elif arbiter_path:
        try:
            audit = ForwardLedger(arbiter_path).decision(symbol, as_of)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            audit["reason"] = "Registro de validación no disponible: " + type(exc).__name__
    if audit.get("winner") and any(
        not math.isclose(b[0] - a[0], audit["period_seconds"], rel_tol=0, abs_tol=.001)
        for a, b in zip(points, points[1:])
    ):
        audit = dict(audit, winner=None, status="abstain",
                     reason="La frecuencia de las velas difiere del estudio prospectivo.")
    if audit.get("withhold"):
        return dict(result, reason=audit["reason"], model_arbiter=audit, selection_basis="rollback_withheld")
    selected = audit.get("winner")
    method = selected or "hybrid"
    result.update(method="ridge_cpu" if method == "ridge" else "ridge_pqfm_cpu",
                  model_arbiter=audit, selection_basis="paired_forward" if selected else "paper_incumbent_unvalidated")
    frozen = audit.get("model_lifecycle",{}).get("calibration",{}).get(method,{}) if selected else {}
    calibrated_forecast = prediction["forecast"][METHODS[method]] + frozen.get("offset",0.)
    external = audit.get("external_learning") or {}
    if external.get("winner") and as_of < external["expires_at"] and all(math.isclose(b[0]-a[0],external["period_seconds"],rel_tol=0,abs_tol=.001)
                                      for a,b in zip(points,points[1:])):
        from learning.external_challenger import predict
        prior = points[-1][1]/points[-2][1]-1
        updated, probability = predict(external["model"],prior,calibrated_forecast)
        before_weight = _live_weight(calibrated_forecast,prediction["variance"],prediction["risk_aversion"],
                                     position_fraction/sleeve,fee_fraction+spread_fraction/2)
        result["target_before_learning"] = min(1., before_weight*sleeve)
        result.update(method="incremental_"+external["winner"],selection_basis="paired_forward_learning",
                      forecast_before_learning=calibrated_forecast,positive_probability=probability,
                      learned_version=external["trial"])
        calibrated_forecast = updated
    # Leave paired research, promoted routes and existing inventory unchanged.
    # Apply this before sizing, not just to the displayed prediction.
    if ((capture_quote or {}).get("owner_open29") and not position_fraction
            and result["selection_basis"] == "paper_incumbent_unvalidated"
            and calibrated_forecast > 0):
        from paper_trading.forecast_limit29 import correct
        try:
            correction = correct(points, capture_quote["book"], calibrated_forecast, as_of)
        except (ArithmeticError, KeyError, TypeError, ValueError):
            return dict(result, reason="entry_forecast_unverified29")
        result["entry_calibration29"] = correction
        calibrated_forecast = correction["used"]
    result.update(forecast_used=calibrated_forecast, calibration=frozen)
    weight = _live_weight(calibrated_forecast,
                          prediction["variance"], prediction["risk_aversion"],
                          position_fraction / sleeve, fee_fraction + spread_fraction / 2)
    if "target_before_learning" in result:
        result["learning_changed_target"] = not math.isclose(result["target_before_learning"], min(1.,weight*sleeve),abs_tol=1e-10)
    return dict(result, target_fraction=min(1., weight*sleeve),
                reason="Objetivo calculado sobre el efectivo y la posición disponibles.",
                forecast=prediction["forecast"], source_at=points[-1][0], input_digest=key)


def offer_completed(path,event,job):
    from paper_trading.forward_capture import schedule
    from paper_trading.model_arbiter import METHODS
    try:
        # A late result cannot be frozen against an old book.
        if not 0<=time.time()-event["quote"]["observed_at"]<=60:return
        prediction=job.result()
        forecast=prediction["forecast"]
        if not all(k in forecast for k in METHODS.values()):return
        through=datetime.fromisoformat(forecast["last_training_label_at"]).timestamp()
        book=event["quote"]
        halfspread=(book["ask"]-book["bid"])/(book["ask"]+book["bid"])
        targets={m:_live_weight(forecast[k],prediction["variance"],prediction["risk_aversion"],
            0.,event["fee"]+halfspread) for m,k in METHODS.items()}
        forecasts={m:{"predicted_return":forecast[k],"latency_ms":prediction["paired_latency_ms"]} for m,k in METHODS.items()}
        schedule(path,dict(event,forecasts=forecasts,targets=targets,variance=prediction["variance"],
              risk_aversion=prediction["risk_aversion"],trained_through=through))
    except (ValueError,TypeError,KeyError,RuntimeError,OSError,ArithmeticError,subprocess.SubprocessError):return
