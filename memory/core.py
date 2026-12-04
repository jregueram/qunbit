"""Ocho memorias con procedencia y corte temporal, en una cadena local verificable."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import sqlite3

KINDS = (
    "episodic",
    "semantic",
    "procedural",
    "operational",
    "error",
    "neural",
    "macro",
    "evolutionary",
)


def stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("Fecha sin huso")
    return dt.astimezone(timezone.utc).isoformat()


class Memory:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS notes(seq INTEGER PRIMARY KEY, ref TEXT UNIQUE, kind TEXT, available TEXT, body TEXT, previous TEXT, digest TEXT)"
            )

    @staticmethod
    def digest(fields):
        return hashlib.sha256(
            json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode()
        ).hexdigest()

    def remember(self, ref, kind, available, source, facts):
        if kind not in KINDS or not source or not ref:
            raise ValueError("Memoria sin procedencia")
        available = stamp(available)
        body = json.dumps(
            {"source": source, "facts": facts},
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT kind,available,body,digest FROM notes WHERE ref=?", (ref,)
            ).fetchone()
            if existing:
                if existing[:3] != (kind, available, body):
                    raise ValueError("Conflicto con evidencia previa")
                return existing[-1]
            last = db.execute(
                "SELECT seq,digest FROM notes ORDER BY seq DESC LIMIT 1"
            ).fetchone() or (0, "")
            fields = [last[0] + 1, ref, kind, available, body, last[1]]
            digest = self.digest(fields)
            db.execute("INSERT INTO notes VALUES(?,?,?,?,?,?,?)", (*fields, digest))
            return digest

    def recall(self, kind, asof):
        if kind not in KINDS:
            raise ValueError("Tipo desconocido")
        cutoff = stamp(asof)
        with closing(sqlite3.connect(self.path)) as db:
            prev = ""
            view = []
            for row in db.execute("SELECT * FROM notes ORDER BY seq"):
                if row[-2] != prev or row[-1] != self.digest(row[:-1]):
                    raise ValueError("Cadena de memoria alterada")
                prev = row[-1]
                if row[2] == kind and row[3] <= cutoff:
                    view.append(
                        {"ref": row[1], "available": row[3], **json.loads(row[4])}
                    )
            return view
