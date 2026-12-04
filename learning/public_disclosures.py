"""Read-only discovery of voluntarily published trade accounts on Money Stack Exchange.

These are attributed declarations for hypothesis discovery. Neither a publication nor
a later price is evidence of a fill. This connector never generates training labels.
"""
import argparse
import gzip
import hashlib
import html
import json
import re
import sqlite3
import time
from contextlib import closing
from html.parser import HTMLParser
from learning.schema_migrations import migrate
from urllib.request import Request, urlopen

API = "https://api.stackexchange.com/2.3/search/advanced?site=money&q=I%20bought%20shares&pagesize=50&filter=withbody&sort=relevance"
DISCLOSURE = re.compile(r"\bI (?:recently |actually |just )?(bought|purchased|sold)\b", re.I)
SECURITY = re.compile(r"\b(shares?|stocks?|ETF|ADRs?)\b", re.I)


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def extract(post):
    parser = VisibleText()
    parser.feed(post.get("body", ""))
    for sentence in re.split(r"(?<=[.!?])\s+|\n", " ".join(parser.parts)):
        match = DISCLOSURE.search(sentence)
        if match and SECURITY.search(sentence) and not re.search(
            r"\b(if|suppose|imagine|say|hypothetically|pretend|what if)\b|\?", sentence, re.I
        ):
            return "sell" if match[1].lower() == "sold" else "buy"
    return None


def ingest(path, posts, captured):
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        migrate(db, "disclosures", ("""CREATE TABLE IF NOT EXISTS external_disclosures(
            source_id INTEGER, revision TEXT, first_seen INTEGER, published INTEGER,
            modified INTEGER, url TEXT, attribution TEXT, license TEXT, side TEXT,
            classification TEXT, PRIMARY KEY(source_id, revision));""",))
        db.execute("BEGIN IMMEDIATE")
        inserted = 0
        for post in posts:
            license_name = post.get("content_license", "")
            link = post.get("link", "")
            if license_name not in {"CC BY-SA 2.5","CC BY-SA 3.0","CC BY-SA 4.0"} or not re.fullmatch(
                r"https://money\.stackexchange\.com/questions/\d+/[\w%-]+/?", link
            ):
                continue
            modified = post.get("last_edit_date", post["creation_date"])
            if not 0 < post["creation_date"] <= modified <= captured:
                continue
            digest = hashlib.sha256(post.get("body","").encode()).hexdigest()
            side = extract(post)
            classification = "retrospective_declaration" if side else "insufficient_evidence"
            inserted += db.execute("INSERT OR IGNORE INTO external_disclosures VALUES(?,?,?,?,?,?,?,?,?,?)", (
                post["question_id"], digest, captured, post["creation_date"], modified, link,
                html.unescape(post.get("owner",{}).get("display_name","")), license_name, side,
                classification)).rowcount
        return inserted


def fetch():
    with urlopen(Request(API, headers={"User-Agent":"QunbitPaperResearch/1"}),timeout=15) as response:
        payload = response.read(2_000_001)
        if len(payload)>2_000_000:
            raise ValueError("Respuesta demasiado grande")
        if payload.startswith(b"\x1f\x8b"):
            payload = gzip.decompress(payload)
        return json.loads(payload)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("database")
    args = cli.parse_args()
    response = fetch()
    print(json.dumps({"captured":ingest(args.database,response["items"],int(time.time())),
                      "quota_remaining":response.get("quota_remaining"), "backoff_seconds":response.get("backoff")}))

class DiscoveryWorker:
    """One reader per authoritative HP. Persist the provider's retry deadline."""
    def __init__(self, path):
        import threading
        self.path = path
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name="public-disclosure-reader", daemon=True)
        with closing(sqlite3.connect(path)) as db:
            migrate(db, "discovery-worker", ("""CREATE TABLE IF NOT EXISTS discovery_state(
                id INTEGER PRIMARY KEY CHECK(id=1), attempted INTEGER, next_attempt INTEGER,
                last_success INTEGER, error TEXT);""",))

    def start(self):
        from learning.public_signals import reload_subscriptions
        reload_subscriptions(self.path)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        self.thread.join(20)

    def poll(self):
        now = int(time.time())
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT next_attempt,last_success FROM discovery_state WHERE id=1").fetchone()
            if row and row[0] > now:
                return row[0]-now
            db.execute("INSERT OR REPLACE INTO discovery_state VALUES(1,?,?,?,NULL)",
                       (now, now+3600, row[1] if row else None))
        try:
            page = fetch()
            ingest(self.path,page["items"],int(time.time()))
            delay = max(21600,int(page.get("backoff",0)),86400 if page.get("quota_remaining",0)<10 else 0)
            error = None
        except Exception as exc:
            delay, error = 3600,type(exc).__name__
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute("""UPDATE discovery_state SET next_attempt=?, error=?,
                last_success=CASE WHEN ? IS NULL THEN ? ELSE last_success END WHERE id=1""",
                (now+delay,error,error,now))
        return delay

    def run(self):
        from learning.public_signals import poll_journals
        import logging
        while not self.stop_event.is_set():
            try:
                poll_journals(self.path)
            except (ValueError, OSError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning("No se pudieron leer los diarios: %s", type(exc).__name__)
            try:
                delay = self.poll()
            except sqlite3.Error:
                delay = 300
            self.stop_event.wait(min(delay, 300))
