
"""Controlled OpenClaw integration for Qunbit."""

import json
import re
import shutil
import subprocess
import threading
import time
from engines.inference.resource_manager import compute_slot
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ALLOWED_MODELS = {
    "gemma4:e2b",
    "gpt-oss:20b"
}


def available():
    return bool(shutil.which("openclaw.cmd"))


INVENTORY_LOCK = threading.Lock()
_inventory_at = None
_inventory_report = None


def _registry(executable, *arguments):
    result = subprocess.run(
        [executable, *arguments, "--json"], cwd=str(ROOT), capture_output=True,
        encoding="utf-8", errors="replace", timeout=90, check=True,
        creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
    )
    return json.loads(result.stdout.lstrip("\ufeff \t\r\n"))


def _public_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value)


def _inventory(executable):
    global _inventory_at, _inventory_report
    with INVENTORY_LOCK:
        if _inventory_at is not None and time.monotonic() - _inventory_at < 120:
            return _inventory_report
        agents = _registry(executable, "agents", "list")
        skills = _registry(executable, "skills", "list", "--agent", "main")["skills"]
        plugins = _registry(executable, "plugins", "list")["plugins"]
        if not all(isinstance(items, list) for items in (agents, skills, plugins)):
            raise RuntimeError("Unexpected OpenClaw registry response")
        team = []
        for agent in agents:
            if not _public_id(agent.get("id")):
                continue
            model = agent.get("model") or ""
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+(?::[a-zA-Z0-9_.-]+)?", model):
                model = "modelo no indicado"
            team.append(agent["id"] + " · " + model)
        ready = sorted(s["name"] for s in skills if s.get("eligible") is True
                       and not s.get("disabled") and _public_id(s.get("name")))
        loaded = sorted(p["id"] for p in plugins if p.get("status") == "loaded"
                        and _public_id(p.get("id")))
        _inventory_report = "\n".join([
            "Inventario local de OpenClaw en el HP. Consulta del registro, sin inferencia.",
            f"Agentes configurados ({len(team)}) · " + ", ".join(team),
            f"Skills disponibles para main ({len(ready)} de {len(skills)}) · " + ", ".join(ready),
            f"Plugins cargados ({len(loaded)} de {len(plugins)}) · " + ", ".join(loaded),
            "Esta consulta enumera las extensiones. No las ha ejecutado.",
        ])
        _inventory_at = time.monotonic()
        return _inventory_report


def run_task(task, model="gemma4:e2b"):
    if model not in ALLOWED_MODELS:
        raise ValueError("Unapproved OpenClaw model")

    executable = shutil.which("openclaw.cmd")

    if not executable:
        raise RuntimeError("OpenClaw unavailable")

    if not isinstance(task, str) or len(task) > 2000:
        raise ValueError("Invalid task")

    if task == "capabilities":
        return {"text": _inventory(executable), "model": None, "provider": "openclaw",
                "device": "HP", "source": "local_registry", "cost": 0}

    # Generative requests only accept fixed public prompts.
    tasks = {
        "status": "Responde solamente: OpenClaw operativo",
        "planning": (
            "Describe un plan general de optimizacion "
            "de recursos de un servidor local."
        )
    }

    if task not in tasks:
        raise ValueError("Task not authorized")

    with compute_slot():
        result = subprocess.run(
            [
                executable,
                "agent", "exec",
                "--model", "ollama/" + model,
                "--local-model-lean",
                "--config-override",
                json.dumps({
                    "tools": {"profile": "minimal"}
                }),
                "--thinking", "off" if task == "status" and model == "gemma4:e2b" else "low",
                "--timeout", "600",
                "--json",
                tasks[task]
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=660,
            check=True
        )

    decoder = json.JSONDecoder()

    # CLI logs may precede the JSON envelope. Never accept a nested payload as a run.
    for header in re.finditer(r"(?m)^\{", result.stdout):
        try:
            data, _ = decoder.raw_decode(result.stdout, header.start())
        except ValueError:
            continue

        if not isinstance(data, dict) or data.get("ok") is not True:
            continue
        text = data.get("final")
        if (data.get("status") == "ok" and data.get("provider") == "ollama"
                and data.get("model") == model and isinstance(text, str) and text.strip()):
            return {
                "text": text.strip(),
                "model": data["model"],
                "provider": "openclaw",
                "upstream_provider": data["provider"],
                "device": "HP",
                "cost": data.get("costUsd")
            }

    raise RuntimeError("Invalid OpenClaw response")
