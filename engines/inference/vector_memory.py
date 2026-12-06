
"""Private persistent semantic memory for Qunbit."""

import json
import math
import sqlite3
import time
from pathlib import Path
from contextlib import closing

from backend.personal_finance import seal, unseal
from engines.inference.ollama_local import embed, MODELS


def connect(directory):
    db = sqlite3.connect(
        Path(directory) / "ai-memory.sqlite3",
        timeout=5
    )

    db.execute("""
        CREATE TABLE IF NOT EXISTS memories(
            id INTEGER PRIMARY KEY,
            owner TEXT NOT NULL,
            model TEXT NOT NULL,
            category TEXT NOT NULL,
            created REAL NOT NULL,
            content BLOB NOT NULL,
            vector BLOB NOT NULL
        )
    """)

    db.execute("""
        CREATE INDEX IF NOT EXISTS memory_owner
        ON memories(owner,model,created)
    """)

    return db


def remember(directory, owner, text,
             category="analysis", model=MODELS["memory"], *, vector=None):

    if not owner or not text.strip():
        raise ValueError("Invalid memory")

    text = text[:6000]
    if vector is None:
        vector = embed(text, model=model)

    with closing(connect(directory)) as db, db:
        db.execute("""
            INSERT INTO memories
            (owner,model,category,created,content,vector)
            VALUES(?,?,?,?,?,?)
        """, (
            owner, model, category, time.time(),
            seal(text),
            seal(json.dumps(vector))
        ))


def cosine(a, b):
    if len(a) != len(b):
        return -1.0

    dot = sum(x*y for x,y in zip(a,b))
    na = math.sqrt(sum(x*x for x in a))
    nb = math.sqrt(sum(y*y for y in b))

    return dot/(na*nb) if na and nb else 0.0


def recall(directory, owner, query,
           limit=5, model=MODELS["memory"], *, vector=None):

    query_vector = embed(query, model=model) if vector is None else vector

    with closing(connect(directory)) as db:
        rows = db.execute("""
            SELECT category,created,content,vector
            FROM memories
            WHERE owner=? AND model=?
            ORDER BY created DESC
            LIMIT 2000
        """, (owner, model)).fetchall()

    results = []

    for category, created, content, vector in rows:
        try:
            score = cosine(
                query_vector,
                json.loads(unseal(vector))
            )

            if score >= 0.45:
                results.append({
                    "category": category,
                    "created": created,
                    "text": unseal(content),
                    "score": score
                })
        except (ValueError, TypeError):
            continue

    results.sort(
        key=lambda item: item["score"],
        reverse=True
    )

    return results[:limit]
