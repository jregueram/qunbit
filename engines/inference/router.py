"""Clasificador consultivo. Motor generativo opcional sobre un GGUF local."""

import json
import math
from pathlib import Path
import threading
from engines.inference import gguf_cli

MODEL_SLOT = threading.BoundedSemaphore(1)


def infer_local(model_path, returns):
    # Solo se abre un archivo local. La API nativa no resuelve URI ni descarga modelos.
    if str(model_path).startswith(("\\\\", "//")):
        raise ValueError("Modelo GGUF local requerido")
    file = Path(model_path).resolve(strict=True)
    if not file.is_file() or file.suffix.lower() != ".gguf":
        raise ValueError("Modelo GGUF local requerido")
    if not MODEL_SLOT.acquire(blocking=False):
        raise ValueError("Motor ocupado")
    try:
        from engines.inference.resource_manager import compute_slot
        with compute_slot(timeout=0):
            if file == gguf_cli.MODEL and gguf_cli.EXE.is_file():
                return gguf_cli.infer(file, returns)
            from llama_cpp import Llama

            model = Llama(
                model_path=str(file), n_ctx=384, n_threads=1, n_gpu_layers=0, verbose=False
            )
            try:
                response = model.create_completion(
                    prompt="Return JSON with regime = up/down/flat for returns "
                    + str(returns),
                    max_tokens=24,
                    temperature=0,
                )
                regime = json.loads(response["choices"][0]["text"])["regime"]
                if regime not in ("up", "down", "flat"):
                    raise ValueError("Salida inválida")
                return regime
            finally:
                model.close()
    finally:
        MODEL_SLOT.release()


def classify(returns, *, local_model=None, quota=1, provider=infer_local):
    if (
        not isinstance(returns, list)
        or not 1 <= len(returns) <= 32
        or any(
            type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 1
            for v in returns
        )
    ):
        raise ValueError("Retornos inválidos")
    total = sum(returns)
    baseline = "up" if total > 0 else "down" if total < 0 else "flat"
    reason = "deterministic_default"
    if local_model and quota > 0:
        try:
            regime = provider(local_model, returns)
            if regime not in ("up", "down", "flat"):
                raise ValueError("Salida inválida")
            if regime != baseline:
                return {
                    "engine": "deterministic",
                    "regime": baseline,
                    "generated_regime": regime,
                    "reason": "model_disagreement",
                    "cost_chf": 0,
                }
            return {
                "engine": "llama.cpp",
                "regime": regime,
                "cost_chf": 0,
            }
        except (
            ImportError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
        ):
            reason = "provider_unavailable"
    elif local_model:
        reason = "quota_exhausted"
    return {
        "engine": "deterministic",
        "regime": baseline,
        "reason": reason,
        "cost_chf": 0,
    }
