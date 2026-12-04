"""Encrypted owner conversations shared by the desktop and Android clients."""
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from backend.identity import Denied
from backend.personal_finance import seal, unseal


def connect(directory):
    db = sqlite3.connect(Path(directory) / "qwen-chat.sqlite3", timeout=3)
    db.execute("""CREATE TABLE IF NOT EXISTS turns(
        owner TEXT NOT NULL, id TEXT NOT NULL, source TEXT NOT NULL, started REAL NOT NULL,
        question BLOB NOT NULL, finished REAL, answer BLOB, PRIMARY KEY(owner,id))""")
    db.execute("CREATE INDEX IF NOT EXISTS chat_changes ON turns(owner,coalesce(finished,started) DESC)")
    return db


def ingest(directory, owner, question, key, *, answer=None):
    if not isinstance(question,str) or not 1 <= len(question.strip()) <= 600:
        raise Denied(400,"Escribe una pregunta de hasta 600 caracteres.")
    if not isinstance(key,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",key):
        raise Denied(400,"Identificador de mensaje no válido.")
    if answer is not None and (not isinstance(answer,str) or not 1 <= len(answer.strip()) <= 6000):
        raise Denied(400,"Respuesta del dispositivo no válida.")
    source = "android" if answer is not None else "hp"
    at = time.time()
    with closing(connect(directory)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT source,question,answer FROM turns WHERE owner=? AND id=?",(owner,key)).fetchone()
        if row:
            if row[0]!=source or unseal(row[1])!=question or (answer is not None and unseal(row[2])!=answer):
                raise Denied(409,"Este identificador ya pertenece a otro mensaje.")
            return False
        db.execute("INSERT INTO turns VALUES(?,?,?,?,?,?,?)",
                   (owner,key,source,at,seal(question),at if answer is not None else None,
                    seal(answer) if answer is not None else None))
    return True


def finish(directory,owner,key,answer):
    with closing(connect(directory)) as db, db:
        db.execute("UPDATE turns SET finished=?,answer=? WHERE owner=? AND id=? AND answer IS NULL",
                   (time.time(),seal(answer),owner,key))


def recent(directory,owner):
    with closing(connect(directory)) as db:
        rows=db.execute("""SELECT id,source,started,question,finished,answer FROM turns
            WHERE owner=? ORDER BY started DESC,rowid DESC LIMIT 50""",(owner,)).fetchall()
    chat=[]
    for key,source,at,question,end,answer in reversed(rows):
        chat.append(dict(role="user",id=key,source=source,at=at,text=unseal(question)))
        if answer is not None:
            chat.append(dict(role="assistant",id=key,source=source,at=end,text=unseal(answer)))
        elif time.time()-at>200:
            chat.append(dict(role="assistant",id=key,source=source,at=at+200,
                             text="El HP no terminó esta respuesta. Puedes volver a preguntarme."))
    return chat

def revision(directory,owner):
    """The latest committed turn for this account, without decrypting the chat."""
    path=Path(directory)/"qwen-chat.sqlite3"
    if not path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.05)) as db:
            row=db.execute("""SELECT coalesce(finished,started) FROM turns WHERE owner=?
                ORDER BY coalesce(finished,started) DESC LIMIT 1""",(owner,)).fetchone()
        return row[0] if row else 0
    except sqlite3.OperationalError:
        return None
