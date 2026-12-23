"""Local Ollama connector for Qunbit."""

import json
import math
from engines.inference.host_capacity import INFERENCE_THREADS
import urllib.request
from engines.inference.resource_manager import compute_slot

BASE_URL = "http://127.0.0.1:11434"
PRIMARY_MODEL = "gpt-oss:20b"

MODELS = {
    "director": "gpt-oss:20b",
    "mathematics": "deepseek-r1:8b",
    "assistant": "qwen3.5:4b",
    "analyst": "qwen3.5:9b",
    "coding": "qwen2.5-coder:7b",
    "documents": "gemma4:12b",
    "automation": "gemma4:e2b",
    "verification": "llama3.1:8b",
    "memory": "bge-m3:latest",
    "embedding": "nomic-embed-text:latest",
}

EMBEDDING_MODELS = {
    MODELS["memory"],
    MODELS["embedding"],
}


def request(endpoint, payload=None, timeout=600):
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        BASE_URL + endpoint,
        data=data,
        headers={"Content-Type": "application/json"},
    )

    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def installed():
    return request("/api/tags").get("models", [])


def running():
    return request("/api/ps").get("models", [])


def chat(messages, model=PRIMARY_MODEL, *, concise=False, timeout=600, slot_timeout=120, max_tokens=None):
    if model not in MODELS.values() or model in EMBEDDING_MODELS:
        raise ValueError("Invalid chat model")

    if max_tokens is not None and (type(max_tokens) is not int or not 32<=max_tokens<=512):
        raise ValueError("Invalid output budget")
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": "60s" if model == PRIMARY_MODEL else "30s",
        "options": {
            "num_ctx": 8192 if model == PRIMARY_MODEL else 4096,
            "temperature": 0.2,
            "num_predict": max_tokens if max_tokens is not None else 512,
            "num_thread": INFERENCE_THREADS,
        },
    }
    # Short background reports need a visible answer within the output budget.
    if concise and model == PRIMARY_MODEL:
        payload["think"] = "low"
    elif concise and model in (MODELS["analyst"], MODELS["assistant"],
                                MODELS["documents"], MODELS["automation"]):
        payload["think"] = False

    with compute_slot(timeout=slot_timeout):
        result = request("/api/chat", payload,timeout=timeout)

    text = result.get("message", {}).get("content", "").strip()
    if not text:
        raise RuntimeError("Ollama returned no answer (done_reason=%s)" % result.get("done_reason"))
    if result.get("model") != model:
        raise RuntimeError("Ollama returned an unexpected model")

    return {
        "model": result["model"],
        "text": text,
        "provider": "ollama",
        "device": "HP",
    }


def embed(text, model=MODELS["memory"]):
    if model not in EMBEDDING_MODELS:
        raise ValueError("Invalid embedding model")

    with compute_slot():
        result = request("/api/embed", {
            "model": model,
            "input": text,
            "keep_alive": 0,
        })

    vectors = result.get("embeddings")
    if result.get("model") != model or not isinstance(vectors, list) or len(vectors) != 1:
        raise RuntimeError("Invalid Ollama embedding envelope")
    vector = vectors[0]
    dimensions = 1024 if model == MODELS["memory"] else 768
    if (not isinstance(vector, list) or len(vector) != dimensions
            or not all(type(value) in (int, float) and math.isfinite(value) for value in vector)):
        raise RuntimeError("Invalid Ollama embedding vector")
    return vector

