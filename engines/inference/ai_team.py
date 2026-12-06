"""Local AI team for Qunbit."""

from engines.inference.ollama_local import chat, MODELS
from engines.inference.resource_manager import ComputeBusy

SPECIALISTS = {
    "general": "assistant",
    "finance": "director",
    "mathematics": "mathematics",
    "analysis": "analyst",
    "coding": "coding",
    "documents": "documents",
    "automation": "automation",
    "verification": "verification",
}


def ask(messages, task="general", *, concise=False):
    role = SPECIALISTS.get(task, "director")
    selected = MODELS[role]

    candidates = list(dict.fromkeys([
        selected,
        MODELS["director"],
        MODELS["assistant"],
    ]))

    errors = []

    for model in candidates:
        try:
            result = chat(messages, model=model, concise=concise)
            result["task"] = task
            result["requested_model"] = selected
            result["fallback"] = model != selected
            return result
        except ComputeBusy:
            # A fallback cannot make the same occupied HP available.
            raise
        except Exception as error:
            errors.append(f"{model}: {type(error).__name__}")

    raise RuntimeError(
        "Local AI team unavailable: " + ", ".join(errors)
    )


def team_status():
    from engines.inference.ollama_local import installed, running

    available = {m["name"] for m in installed()}
    active = {m["name"] for m in running()}

    return [
        {
            "role": role,
            "model": model,
            "installed": model in available,
            "loaded": model in active,
        }
        for role, model in MODELS.items()
    ]
