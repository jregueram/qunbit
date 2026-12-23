"""Admission for the actual owner ledger, never a renamed rehearsal database."""
from contextlib import closing
from pathlib import Path
import json,re,sqlite3
from paper_trading.native_currency import NativeInputError
from paper_trading.native_cutover_preflight import fingerprint

ROOT=Path(__file__).resolve().parents[1]
SCHEMA="""CREATE TABLE IF NOT EXISTS native_owner_activation(
 id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL, digest TEXT NOT NULL)"""

def operational_path(path):
    return Path(path).resolve()==(ROOT/"data/qunbit-v02/paper_v2.sqlite3").resolve()

def validate_activation(db,source_sha,plan_sha):
    row=db.execute("SELECT body,digest FROM native_owner_activation WHERE id=1").fetchone()
    if row is None:raise NativeInputError("owner_activation_missing")
    b=json.loads(row[0])
    if (fingerprint(b)!=row[1] or b.get("kind")!="owner_operational_paper_v1"
        or b.get("scope")!="owner" or b.get("mode")!="paper"
        or b.get("source_sha256")!=source_sha or b.get("plan_sha256")!=plan_sha
        or not re.fullmatch(r"[a-f0-9]{64}",b.get("backup_sha256",""))):
        raise NativeInputError("owner_activation_invalid")
    return b

def admit(path):
    path=Path(path).resolve(strict=True)
    if path.name=="paper_v2.sqlite3" and path.parent.name=="cutover-rehearsal88" and "qunbit-v02" not in path.parts:
        return False
    if not operational_path(path):raise NativeInputError("rehearsal_path_required")
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
            row=db.execute("SELECT source_sha,plan_sha,state FROM native_epoch WHERE id=1").fetchone()
            if row is None or row[2]!="operational_paper":raise NativeInputError("owner_activation_missing")
            validate_activation(db,row[0],row[1])
    except sqlite3.Error as exc:
        raise NativeInputError("owner_activation_missing") from exc
    return True
