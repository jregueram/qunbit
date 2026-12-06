"""Role-scoped OpenClaw inventory and read-only paper research guidance."""
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
from agents import skill_actions
from threading import Lock, Thread
import time
from uuid import uuid4

from agents.role_inference import assignment
from backend.identity import Denied
from engines.inference.openclaw_bridge import _registry

# A bounded, Spanish application of the named procedure to the role's supplied evidence.
# The native shell, remote sources, personal Knowledge vault and trading authority are not delegated.
GUIDES = {
    "knowledge-source-ingest": ((1, 2, 3, 4, 5, 6, 8, 9, 14, 15, 16, 17, 18, 26, 31, 39),
        "Para cada dato material, conserva el origen, el instrumento y la fecha observada. Indica si la fuente cambió o falta."),
    "knowledge-entities": ((2, 4, 5, 9, 16, 17, 18, 20, 26, 39),
        "Comprueba la identidad de la empresa, mercado o fuente antes de atribuirle un dato. Explicita cualquier ambigüedad."),
    "knowledge-claim-consolidation": ((11, 12, 13, 15, 20, 24, 29, 30, 31, 32, 38, 39),
        "Contrasta las afirmaciones repetidas conservando la evidencia y la fecha de cada una. Señala si un dato más reciente sustituye al anterior."),
    "knowledge-correct": ((12, 13, 14, 22, 25, 26, 29, 30, 32, 34, 38),
        "Identifica la afirmación concreta que la evidencia contradice, indica con qué registro y conserva su procedencia. Distingue un error de un dato insuficiente."),
    "knowledge-recall": ((1, 3, 7, 10, 11, 19, 23, 25, 30, 31, 32, 33, 34, 35, 40),
        "Fundamenta la respuesta únicamente en los registros entregados a este rol. Cita el ciclo o la fuente y su fecha cuando existan."),
    "spike": ((6, 7, 8, 10, 19, 21, 22, 23, 24, 33, 34, 35, 36, 37),
        "Compara la hipótesis con un criterio comprobable en los datos disponibles. Distingue el resultado observado de una prueba aún pendiente."),
    "healthcheck": ((27, 28, 35, 36, 37, 40),
        "Revisa los indicadores disponibles sobre disponibilidad, recursos y recuperación. Señala lo observado y qué comprobación quedaría pendiente."),
}
INVENTORY_ONLY = {
    "add-model-provider":"Modifica la configuración de proveedores y credenciales.",
    "browser-automation":"Controla un navegador y sesiones externas.",
    "canvas":"Presenta contenido en un dispositivo conectado.",
    "clawhub":"Instala o actualiza extensiones de terceros.",
    "cloud-image-bake":"Crea imágenes y aprovisiona infraestructura externa.",
    "configure-channel":"Configura canales de comunicación y credenciales.",
    "control-ui":"Administra la interfaz y las sesiones de OpenClaw.",
    "create-blobster":"Crea recursos y contenidos de un proyecto creativo.",
    "create-template":"Escribe plantillas y archivos de proyecto.",
    "creative-project":"Organiza un proyecto creativo y sus archivos.",
    "diagram-maker":"Genera y guarda diagramas; los roles paper emiten dictámenes textuales.",
    "knowledge-automation":"Crea automatizaciones sobre una bóveda de conocimiento.",
    "knowledge-capture":"Escribe registros en la bóveda de conocimiento.",
    "knowledge-ingest":"Importa documentos en una bóveda; los roles reciben sus registros paper directamente.",
    "knowledge-meeting-ingest":"Necesita actas o transcripciones y escribe en la bóveda.",
    "meme-maker":"Genera imágenes humorísticas.",
    "node-connect":"Empareja y configura nuevos nodos.",
    "node-inspect-debugger":"Inicia o gestiona sesiones de depuración de procesos.",
    "notion":"Requiere acceso a un espacio de Notion para consultar o editar su contenido.",
    "obsidian-vault-maintainer":"Reorganiza y escribe en una bóveda de Obsidian.",
    "skill-creator":"Crea o modifica extensiones de OpenClaw.",
    "visualize":"Publica widgets en la interfaz de OpenClaw; el panel de Qunbit usa sus propios componentes.",
    "weather":"Consulta un servicio meteorológico externo; la canalización paper no consume esa fuente.",
    "wiki-maintainer":"Actualiza páginas y enlaces de una wiki externa al libro paper.",
}
MAX_AGE = 21600
AGENTS = frozenset(("main", "analyst", "assistant", "coding", "mathematics", "automation", "documents", "verification"))
_LOCK = Lock()
_QUEUE = []
_ATTEMPT = {}
_WORKING = False


def _agent(role):
    if type(role) is not int or not 1 <= role <= 40:
        raise Denied(400, "Rol no válido.")
    info = assignment(role)
    agent = "main" if info["specialist"] == "director" else info["specialist"]
    if agent not in AGENTS:
        raise ValueError("Especialista sin agente OpenClaw.")
    return agent, info["model"]


def _file(directory, agent):
    return Path(directory) / "role-skills" / (agent + ".json")


def _read(directory, agent):
    path = _file(directory, agent)
    try:
        if path.stat().st_size > 500000:
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(obj["skills"], list) and type(obj["checked_at"]) in (float, int):
            return obj
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _collect(directory, agent):
    cli = shutil.which("openclaw.cmd")
    if not cli:
        raise RuntimeError("OpenClaw ausente.")
    data = _registry(cli, "skills", "list", "--agent", agent)["skills"]
    if not isinstance(data, list):
        raise ValueError("Catálogo no válido.")
    rows = []
    for item in data:
        name = item.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name):
            continue
        absent = item.get("missing") or {}
        missing = [kind + ": " + value for kind in ("bins", "anyBins", "env", "config", "os")
                   for value in (absent.get(kind) or []) if isinstance(value, str)
                   and re.fullmatch(r"[A-Za-z0-9_.:/ -]{1,100}", value)]
        rows.append(dict(name=name, eligible=item.get("eligible") is True, disabled=item.get("disabled") is True,
                         blocked=bool(item.get("blockedByAgentFilter") or item.get("blockedByAllowlist")),
                         missing=missing, source=item.get("source", "")))
    path = _file(directory, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix("." + uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(dict(checked_at=time.time(), skills=rows)), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _worker():
    global _WORKING
    while True:
        with _LOCK:
            if not _QUEUE:
                _WORKING = False
                return
            directory, agent = _QUEUE.pop(0)
        try:
            _collect(directory, agent)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
            logging.getLogger(__name__).warning("Inventario OpenClaw no disponible para %s", agent)


def _request(directory, agent, cache):
    global _WORKING
    if cache and 0 <= time.time() - cache["checked_at"] <= MAX_AGE:
        return "ready"
    key = (Path(directory).resolve(), agent)
    with _LOCK:
        if time.monotonic() - _ATTEMPT.get(key, -1e12) >= 300:
            _ATTEMPT[key] = time.monotonic()
            _QUEUE.append(key)
            if not _WORKING:
                _WORKING = True
                Thread(target=_worker, name="openclaw-role-inventory", daemon=True).start()
        return "cached" if cache else ("refreshing" if _WORKING else "unavailable")


@lru_cache(maxsize=64)
def _sha(path, mtime, size):
    if not 0 < size <= 131072:
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _document(name, source):
    # Require the active package's procedure and the installed vendor copy to agree.
    base = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "openclaw"
    if source == "openclaw-bundled":
        vendor = active = base / "skills" / name / "SKILL.md"
    elif source == "openclaw-custodian" and name == "diagnose-gateway":
        vendor = active = base / "custodian-skills" / name / "SKILL.md"
    elif source == "openclaw-extra" and name.startswith("knowledge-"):
        vendor = base / "dist" / "extensions" / "knowledge" / "skills" / name / "SKILL.md"
        active = Path.home() / ".openclaw" / "plugin-skills" / name / "SKILL.md"
    else:
        return None
    try:
        def digest(p):
            stat = p.stat()
            return _sha(p, stat.st_mtime_ns, stat.st_size)
        a, b = digest(vendor), digest(active)
        return a if a and a == b else None
    except OSError:
        return None


def _row(item, role):
    name = item["name"]
    possible, _ = GUIDES.get(name, (skill_actions.ROLES.get(name, ()), None))
    missing = item.get("missing") or []
    roles = []
    if item.get("disabled"):
        state, reason = "disabled", "Desactivada en la configuración de este agente."
    elif item.get("blocked"):
        state, reason = "blocked", "La política de este agente la excluye."
    elif not item.get("eligible"):
        state, reason = "missing", "OpenClaw indica requisitos pendientes." if missing else "OpenClaw no la declara elegible."
    elif possible and (role is None or role in possible):
        if _document(name, item.get("source")):
            roles = list(possible)
            if name in GUIDES:
                state, reason = "integrated", "Procedimiento de lectura aplicado a los registros paper del rol."
            else:
                state, reason = "on_demand", "Comprobación nativa de configuración disponible por solicitud expresa."
        else:
            state, reason = "unavailable", "El procedimiento local no coincide con el de la instalación de OpenClaw."
    else:
        state = "eligible"
        reason = ("Se utiliza en otros roles de Qunbit." if possible else
                  INVENTORY_ONLY.get(name, "Registrada en OpenClaw. Qunbit carece de un adaptador para esta capacidad."))
    return dict(name=name, state=state, reason=reason, missing=missing, roles=roles,
                use_mode=("paper_guidance" if state == "integrated" else "native_check" if state == "on_demand" else None),
                native_roles=[r for r in skill_actions.ROLES.get(name, ()) if r in roles])


def report(directory, role=None):
    agent, model = ("main", None) if role is None else _agent(role)
    cache = _read(directory, agent)
    state = _request(directory, agent, cache)
    rows = [_row(item, role) for item in cache["skills"]] if cache else []
    if role is None:
        # The global list uses main for discovery, then certifies each role against its actual agent.
        by_agent = {"main": {r["name"]: r for r in rows}}
        for ag in AGENTS - {"main"}:
            data = _read(directory, ag)
            _request(directory, ag, data)
            by_agent[ag] = ({s["name"]: _row(s, None) for s in data["skills"]} if data and
                            0 <= time.time() - data["checked_at"] <= MAX_AGE else {})
        for row in rows:
            if row["roles"]:
                row["roles"] = [r for r in row["roles"] if
                    by_agent[_agent(r)[0]].get(row["name"], {}).get("state") in ("integrated", "on_demand")]
                row["native_roles"] = [r for r in row["native_roles"] if r in row["roles"]]
    return dict(role=role, agent=agent, model=model if role else None, checked_at=cache["checked_at"] if cache else None,
                state=state, skills=rows, counts={key: sum(row["state"] in members for row in rows)
                for key,members in {"integrated": ("integrated",), "on_demand": ("on_demand",),
                    "inventory_only": ("eligible",), "ineligible": ("missing","blocked","disabled","unavailable")}.items()})


def guidance(directory, role):
    agent, _ = _agent(role)
    data = _read(directory, agent)
    if _request(directory, agent, data) != "ready":
        return dict(agent=agent, eligible=[], instructions=[])
    allow = [s["name"] for s in data["skills"] if s["name"] in GUIDES
             and _row(s, role)["state"] == "integrated"]
    return dict(agent=agent, eligible=allow, instructions=[GUIDES[n][1] for n in allow])


def inspect_procedure(directory, role, name):
    agent, model = _agent(role)
    if not isinstance(name, str) or name not in GUIDES or role not in GUIDES[name][0]:
        raise Denied(400, "Procedimiento no asignado a este rol.")
    data = _read(directory, agent)
    if _request(directory, agent, data) != "ready":
        raise Denied(503, "Actualizando el catálogo de OpenClaw.")
    row = next((s for s in data["skills"] if s["name"] == name), None)
    if not row or _row(row, role)["state"] != "integrated":
        raise Denied(409, "Procedimiento no habilitado para el rol.")
    return dict(role=role, agent=agent, model=model, skill=name, action="catalog_metadata",
                observed_at=data["checked_at"], source=row["source"], sha256=_document(name,row["source"]),
                use_mode="registry_inspection", instruction=GUIDES[name][1])


def api(directory, body, owner=None):
    action = body.get("action")
    if action == "installed_skills" and set(body) == {"action"}:
        return report(directory)
    if action == "role_skills" and set(body) == {"action", "role"}:
        _agent(body["role"])
        return report(directory, body["role"])
    if action == "inspect_role_skill" and set(body) == {"action", "role", "skill"}:
        return inspect_procedure(directory, body["role"], body["skill"])
    if action in ("run_role_skill", "role_skill_receipt") and set(body) == {"action", "role", "skill"}:
        role, name = body["role"], body["skill"]
        agent, model = _agent(role)
        if not owner or not isinstance(name, str) or role not in skill_actions.ROLES.get(name, ()):
            raise Denied(400, "Comprobación no asignada a este rol.")
        if action == "role_skill_receipt":
            return skill_actions.latest(directory,owner,role,name)
        data = _read(directory,agent)
        if _request(directory,agent,data) != "ready":
            raise Denied(503, "Actualizando el inventario de OpenClaw.")
        match = next((r for r in data["skills"] if r["name"] == name), None)
        if not match or role not in _row(match,role)["native_roles"]:
            raise Denied(409, "La instalación actual no confirma esta capacidad.")
        return skill_actions.start(directory,owner,role,name,agent,_document(name,match["source"]))
    raise Denied(400, "Campos de la consulta de capacidades incorrectos.")
