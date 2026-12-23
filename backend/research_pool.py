"""Optional public-data research, with exact deterministic receipts and local fallback.

Only integer vectors travel to the auxiliary clients. Identifiers in a news batch
are local to that batch. Never send an article, ticker, URL, position or order.
"""
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from agents import editorial
from agents.sources import SourceCache
from backend import history_pool132 as history
from engines.inference import compute_queue as queue

NEWS = "public_news_overlap_v1"
WINDOWS = (6, 12, 24)
WAIT = 45
MAX_RATE = 1200
TOPICS = ("tipos", "precios", "empleo", "energía", "cripto")
WORDS = ({"rates","rate","monetary","interes","tipos","bce","ecb","fed","interest"},
         {"inflation","inflacion","prices","precios","cpi","ipc"},
         {"jobs","wages","employment","salarios","paro","unemployment","empleo"},
         {"oil","petroleo","energy","gas","energia","brent"},
         {"bitcoin","ethereum","crypto","cripto","btc","eth"})
STOP = set("the and for after with that from this were what how why are has los las para con por del que una como sus mas".split())


def public_titles(directory, now):
    path = Path(directory) / "agent-public-sources.json"
    if not path.is_file():
        return []
    records = json.loads(path.read_bytes())
    sources = ("news", "editorial", "mundo", *editorial.MARKET_FEEDS)
    titles = []
    for key in sources:
        row = records.get(key, {})
        if not 0 <= now - row.get("timestamp", 0) < 3600:
            continue
        if row.get("digest") != SourceCache.digest(row.get("data")):
            continue
        for article in row["data"][:8]:
            title = article.get("title")
            if isinstance(title, str) and title.strip():
                titles.append(" ".join(title.split())[:220])
    return titles


def token_rows(titles):
    vocab = {}
    rows = []
    for title in titles[:48]:
        plain = unicodedata.normalize("NFKD", title.casefold()).encode("ascii","ignore").decode()
        words = set(re.findall(r"[a-z]{3,}", plain)) - STOP
        if not words:
            continue
        flags = sum(1 << i for i, group in enumerate(WORDS) if group & words)
        ids = sorted(vocab.setdefault(w, len(vocab)) for w in sorted(words)[:24])
        rows.append([flags, *ids])
    return rows


def news_input(rows):
    return (isinstance(rows, list) and 1 <= len(rows) <= 48 and
            all(isinstance(row,list) and 2 <= len(row) <= 25 and
                all(type(n) is int and 0 <= n <= 1152 for n in row) and row[0] < 32
                and row[1:] == sorted(set(row[1:])) for row in rows))


def news_result(rows):
    # Jaccard overlap >= 0.6, calculated with integers for browser parity.
    sets = [set(row[1:]) for row in rows]
    similar = sum(5*len(a & b) >= 3*len(a | b)
                  for index, a in enumerate(sets) for b in sets[:index])
    counts = [sum(bool(row[0] & (1 << i)) for row in rows) for i in range(5)]
    return dict(articles=len(rows), similar_pairs=similar, topics=counts)


def history_result(values):
    moments = [[sum(values[-n:]),sum(v*v for v in values[-n:])] for n in WINDOWS]
    return dict(starts=history.nearest(values), moments=moments)


def public_result(kind, payload):
    if kind == NEWS and news_input(payload.get("rows")):
        return news_result(payload["rows"])
    if kind == history.KIND and history.admissible(payload):
        return history_result(payload["returns_bp"])


def valid(kind, payload, result):
    expected = public_result(kind, payload)
    # JSON comparison also rejects booleans or floats pretending to be integers.
    return expected is not None and json.dumps(expected,sort_keys=True) == json.dumps(result,sort_keys=True)


def offer_news(directory, pool, now):
    titles = public_titles(directory, now)
    rows = token_rows(titles)
    if not news_input(rows):
        return
    key = hashlib.sha256(json.dumps([NEWS, int(now//900), titles], ensure_ascii=True).encode()).hexdigest()[:32]
    return queue.submit(directory, pool, NEWS, {"rows":rows}, ttl=300, job_id=key)


def cover(directory, pool, stopping, limit=8):
    # Existing leases always win. The owner process never waits on a client.
    for _ in range(limit):
        if stopping.is_set():
            break
        job = queue.claim(directory, pool, "hp", [history.KIND, NEWS], lease=12, min_age=WAIT)
        if not job:
            break
        result = public_result(job["kind"], job["payload"])
        if result is not None:
            queue.complete(directory, pool, "hp", job["id"], job["token"], result, validate=valid)


def snapshot(directory, pool, now):
    path = (Path(directory)/queue.FILE).resolve()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.4)) as db:
        rows = db.execute("""SELECT kind,state,CASE WHEN worker='hp' THEN 'local'
            WHEN worker LIKE 'volunteer-%' THEN 'volunteer'
            WHEN worker LIKE 'android-%' THEN 'android' ELSE 'other' END, count(*)
            FROM jobs WHERE owner=? AND kind IN (?,?) AND created BETWEEN ? AND ?
            GROUP BY 1,2,3""",(pool,history.KIND,NEWS,now-86400,now)).fetchall()
        result = dict(counts=[dict(kind=k,state=s,source=w,n=n) for k,s,w,n in rows])
        for kind in (NEWS,history.KIND):
            row = db.execute("""SELECT payload,result,finished FROM jobs WHERE owner=? AND kind=?
                AND state='completed' AND finished BETWEEN ? AND ? ORDER BY finished DESC LIMIT 1""",
                (pool,kind,now-86400,now)).fetchone()
            if not row:
                continue
            p, proof = json.loads(row[0]),json.loads(row[1])
            if not valid(kind,p,proof):
                continue
            if kind == NEWS:
                result["news"] = dict(at=row[2], articles=proof["articles"], similar_pairs=proof["similar_pairs"],
                    topics=dict(zip(TOPICS, proof["topics"])))
            else:
                result["market"] = dict(instrument=p.get("instrument"), at=row[2], end=p.get("end"),
                    windows=[dict(minutes=n*5, mean_bp=round(s/n,3),
                        std_bp=round(math.sqrt(max(0,n*ss-s*s))/n,3))
                        for n,(s,ss) in zip(WINDOWS,proof["moments"])])
        return result
