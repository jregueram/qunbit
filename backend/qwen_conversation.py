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

    db.execute("""CREATE TABLE IF NOT EXISTS turn_models(
        owner TEXT NOT NULL,
        id TEXT NOT NULL,
        model TEXT NOT NULL,
        PRIMARY KEY(owner,id)
    )""")
    db.commit()
    return db


DEVICE_MODEL = "Qwen2.5-0.5B-Instruct-Q4_K_M"


def ingest(directory, owner, question, key, *, answer=None, model=None, allow_new=True):
    if model is not None and (answer is None or model != DEVICE_MODEL):
        raise Denied(400, "Modelo de dispositivo desconocido.")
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
            try:
                matches=(row[0]==source and unseal(row[1])==question and
                         (answer is None or unseal(row[2])==answer))
            except (OSError,ValueError,TypeError):
                matches=False
            if not matches:
                raise Denied(409,"Este identificador ya pertenece a otro mensaje.")
            return False
        if not allow_new:
            raise Denied(409, "El equipo IA está respondiendo.")
        db.execute("INSERT INTO turns VALUES(?,?,?,?,?,?,?)",
                   (owner,key,source,at,seal(question),at if answer is not None else None,
                    seal(answer) if answer is not None else None))
        if model is not None:
            db.execute("INSERT INTO turn_models(owner,id,model) VALUES(?,?,?)", (owner,key,model))
    return True



def finish(directory,owner,key,answer,*,model=None):
    with closing(connect(directory)) as db, db:
        cursor = db.execute(
            "UPDATE turns SET finished=?,answer=? "
            "WHERE owner=? AND id=? AND answer IS NULL",
            (time.time(),seal(answer),owner,key)
        )

        if cursor.rowcount == 1 and model:
            db.execute(
                "INSERT OR REPLACE INTO turn_models "
                "VALUES(?,?,?)",
                (owner,key,model)
            )


def recent(directory,owner):
    return recent_with_status(directory, owner)[0]


def recent_with_status(directory,owner):
    with closing(connect(directory)) as db:
        rows=db.execute("""SELECT t.id,t.source,t.started,t.question,
            t.finished,t.answer,m.model FROM turns t
            LEFT JOIN turn_models m
            ON m.owner=t.owner AND m.id=t.id
            WHERE t.owner=?
            ORDER BY t.started DESC,t.rowid DESC LIMIT 50""",(owner,)).fetchall()
    chat=[]
    unavailable=0
    for key,source,at,question,end,answer,model in reversed(rows):
        # DPAPI belongs to the original Windows profile. Never overwrite an
        # unavailable turn or feed half a conversation to a local model.
        try:
            prompt=unseal(question)
            reply=unseal(answer) if answer is not None else None
            if not isinstance(prompt,str) or (answer is not None and not isinstance(reply,str)):
                raise ValueError("chat_turn")
        except (OSError,ValueError,TypeError):
            unavailable+=1
            continue
        chat.append(dict(role="user",id=key,source=source,at=at,text=prompt))
        if answer is not None:
            chat.append(dict(role="assistant",id=key,source=source,at=end,text=reply,model=model))
        elif time.time()-at>1900:
            chat.append(dict(role="assistant",id=key,source=source,at=at+1900,
                             text="El HP no terminó esta respuesta. Puedes volver a preguntarme."))
    return chat,unavailable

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
