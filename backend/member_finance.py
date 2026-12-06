"""Private member finances, keyed solely by the authenticated community session."""
import re
from pathlib import Path

from backend.identity import Denied
from backend.personal_api import serve


def handle(app, member, req, body):
    reserved = {"owner", "username", "investor", "member_id", "directory", "space"}
    if reserved.intersection(body) or set(req.args) - {"month"}:
        raise Denied(400, "La sesión identifica tu espacio personal.")
    months = req.args.getlist("month")
    if months and (len(months) != 1 or not re.fullmatch(r"[1-9][0-9]{3}-(?:0[1-9]|1[0-2])", months[0])):
        raise Denied(400, "Selecciona un mes válido.")
    if str(body.get("action", "")).startswith("bank_"):
        raise Denied(403, "La conexión bancaria directa no está habilitada para cuentas individuales.")
    directory = Path(app.engine.directory) / "member-spaces" / app.community.workspace(member)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        result = serve(directory, "member", req.method, req.args, body)
    except ValueError as exc:
        raise Denied(400, str(exc)) from exc
    if req.method == "GET":
        # Personal bank connectors belong to the server owner. Members use manual inputs and imports.
        result.pop("bank_connections", None)
        result["individual_workspace"] = True
    return app.json(result)
