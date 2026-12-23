"""Reconcile an interrupted public release against the signed bytes actually available online."""
from contextlib import closing
import json
import re
import sqlite3

from scripts.release_transition import event


def intent(root, meta, revision):
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("La intención de publicación requiere una revisión inmutable")
    data = {"meta": dict(meta), "revision": revision}
    event(root, meta, "publication", "publication_intent", data)


def latest_event(root, meta, target, phase):
    journal = root / "data/qunbit-v02/delivery-history/transitions.sqlite3"
    if not journal.is_file():
        return None
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        row = db.execute("SELECT evidence FROM events WHERE version=? AND sha=? AND target=? AND phase=? ORDER BY id DESC LIMIT 1",
                         (meta["versionCode"], meta["sha256"], target, phase)).fetchone()
    return json.loads(row[0]) if row else None


def unconfirmed(root, current_meta):
    journal = root / "data/qunbit-v02/delivery-history/transitions.sqlite3"
    if not journal.is_file():
        return None
    code = (current_meta or {}).get("versionCode", 0)
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        row = db.execute("""SELECT version,sha,evidence FROM events
                           WHERE target='publication' AND phase='publication_intent' AND version>=?
                           ORDER BY version DESC,id DESC LIMIT 1""", (code,)).fetchone()
        if row is None:
            return None
        confirmed = db.execute("""SELECT 1 FROM events WHERE target='publication'
                               AND phase='full_download_verified' AND version=? AND sha=? LIMIT 1""", row[:2]).fetchone()
    if confirmed:
        return None
    data = json.loads(row[2])
    if (data["meta"]["versionCode"], data["meta"]["sha256"]) != row[:2]:
        raise ValueError("La intención de publicación no coincide con la identidad registrada")
    return data
