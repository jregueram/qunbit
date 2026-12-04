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

ROOT = Path(__file__).resolve().parents[1]
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hybrid-forecast")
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
    from paper_trading.scientific_worker import worker
    start = time.perf_counter()
    answer = worker.forecast(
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
        schedule_signals(Path(arbiter_path).with_name('public-learning.sqlite3'),event)
        schedule(arbiter_path, event)
    with _lock:
        job = _jobs.get(key)
        if job is None:
            if sum(not f.done() for f in _jobs.values()) >= 4:
                return dict(result, reason="Analizador ocupado con otras series fechadas.")
            if len(_jobs) >= 128:
                del _jobs[next(k for k,f in _jobs.items() if f.done())]
            job = _jobs[key] = _pool.submit(_forecast, request)
    if not job.done():
        return dict(result, reason="Calculando la propuesta híbrida.")
    try:
        prediction = job.result()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        with _lock:
            if _jobs.get(key) is job:
                del _jobs[key]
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
    result.update(forecast_used=calibrated_forecast, calibration=frozen)
    weight = _live_weight(calibrated_forecast,
                          prediction["variance"], prediction["risk_aversion"],
                          position_fraction / sleeve, fee_fraction + spread_fraction / 2)
    if "target_before_learning" in result:
        result["learning_changed_target"] = not math.isclose(result["target_before_learning"], min(1.,weight*sleeve),abs_tol=1e-10)
    return dict(result, target_fraction=min(1., weight*sleeve),
                reason="Objetivo calculado sobre el efectivo y la posición disponibles.",
                forecast=prediction["forecast"], source_at=points[-1][0], input_digest=key)
