"""Read-only QPU shadow auditor. Runs a local Qwen GGUF only for unseen incidents."""
import json
import os
import re
import sqlite3
import subprocess
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/qunbit-v02"
HOME = Path(os.environ["LOCALAPPDATA"]) / "Qunbit/qwen-audit"
QUERIES = [
    ("ibm", "qpu-evidence.sqlite3", "SELECT 'IBM Quantum',input_hash,job_id,created,expires,status,completed FROM jobs"),
    ("pool", "qpu-multiproveedor/evidence.sqlite3", "SELECT provider,input_hash,job_id,created,expires,state,received FROM work"),
    ("quafu", "quafu-sqc.sqlite3", "SELECT 'Quafu-SQC',input_hash,job_id,created,expires,state,received FROM work"),
    ("belenos", "belenos-live.sqlite3", """SELECT 'Quandela Cloud',s.input_hash,s.job_id,s.started,o.expires,s.state,r.received
        FROM submissions s JOIN opportunities o USING(input_hash) LEFT JOIN results r ON r.input_hash=s.input_hash AND r.job_id=s.job_id"""),
    ("providers", "belenos-live.sqlite3", """SELECT s.provider,s.input_hash,s.job_id,s.started,o.expires,s.state,r.received
        FROM provider_submissions s JOIN opportunities o USING(input_hash) LEFT JOIN provider_results r
        ON r.provider=s.provider AND r.input_hash=s.input_hash AND r.job_id=s.job_id"""),
]


def outcome(state, received, deadline):
    if state in ("late", "expired") or (state in ("completed", "received") and received is not None and received >= deadline):
        return "late" if received is not None else "expired"
    if state in ("failed", "invalid", "refused", "cancelled", "canceled"):
        return "failed"
    if state in ("completed", "received") and received is not None:
        return "timely"
    return None


def advise(samples):
    prompt = ("<|im_start|>system\nYou audit QPU dispatch in shadow mode. Choose a minimum remaining lifetime in seconds "
              "for future submissions on this same route. Choose KEEP for failures without evidence that time was the cause. "
              "Avoid losing timely results. Options: KEEP, 60, 120, 180, 240.<|im_end|>\n<|im_start|>user\n"
              + json.dumps(samples) + "<|im_end|>\n<|im_start|>assistant\n")
    return generate(prompt, ["KEEP", "60", "120", "180", "240"])


def investment(samples, options, research_topics=()):
    prompt = ("<|im_start|>system\nChoose one venue to test skipping new paper entries. "
              "Public research topics (hypotheses only): "+json.dumps(research_topics)+". Data: count and total net profit in cents. Pick the most concerning route for a forward test."
              "<|im_end|>\n<|im_start|>user\n"+json.dumps(samples)+"<|im_end|>\n<|im_start|>assistant\n")
    return generate(prompt, options)


def legacy_available():
    return (HOME / "model.gguf").is_file() and (HOME / "runtime/llama-cli.exe").is_file()


def generate(prompt, options, *, timeout=180):
    from engines.inference.resource_manager import run_legacy_inference
    proc = run_legacy_inference([str(HOME / "runtime/llama-cli.exe"), "-m", str(HOME / "model.gguf"),
        "-p", prompt, "-no-cnv", "--no-display-prompt", "--no-warmup", "--temp", "0", "-t", "2",
        "-c", "2048", "-n", "8", "--grammar", "root ::= " + " | ".join(json.dumps(x) for x in options)],
        capture_output=True, timeout=timeout, check=True, encoding="utf-8", errors="replace")
    answer = proc.stdout.strip()
    match = re.fullmatch(r"("+"|".join(map(re.escape,options))+r")(?:\s*\[end of text\])?", answer)
    if not match:
        raise ValueError("Unexpected local model response: " + repr(answer[:100]))
    return match[1]


def audit():
    with closing(sqlite3.connect(HOME / "audit.sqlite3", timeout=5)) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS events(route TEXT,provider TEXT,id TEXT,job TEXT,started REAL,budget REAL,
          outcome TEXT,latency REAL,reviewed INTEGER DEFAULT 0,shadow TEXT,PRIMARY KEY(route,provider,id));
        CREATE TABLE IF NOT EXISTS proposals(route TEXT,provider TEXT,created REAL,choice TEXT,context TEXT);
        CREATE TABLE IF NOT EXISTS runs(at REAL,report TEXT);
        """)
        gaps = []
        for route, filename, sql in QUERIES:
            try:
                with closing(sqlite3.connect((DATA / filename).resolve().as_uri() + "?mode=ro", uri=True)) as src:
                    rows = src.execute(sql).fetchall()
            except sqlite3.Error as exc:
                gaps.append([route, str(exc)])
                continue
            with db:
                for provider, key, job, start, end, state, receipt in rows:
                    result = outcome(state, receipt, end)
                    if result is None:
                        continue
                    previous = db.execute("SELECT choice FROM proposals WHERE route=? AND provider=? AND created<? ORDER BY created DESC LIMIT 1",
                                          (route, provider, start)).fetchone()
                    budget = end - start
                    choice = None if not previous else ("skip" if previous[0] != "KEEP" and budget < int(previous[0]) else "send")
                    db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?,?,0,?)",
                               (route, provider, key, job, start, budget, result, None if receipt is None else receipt-start, choice))
        groups = defaultdict(list)
        for route, provider, key, result, budget, latency in db.execute(
                "SELECT route,provider,id,outcome,budget,latency FROM events WHERE reviewed=0 AND outcome!='timely' ORDER BY started"):
            groups[route, provider].append((key, result, budget, latency))
        for (route, provider), events in groups.items():
            for offset in range(0, len(events), 12):
                batch = events[offset:offset+12]
                samples = dict(provider=provider, incidents=[dict(outcome=r, remaining_s=round(b), elapsed_s=None if l is None else round(l))
                                                            for _,r,b,l in batch])
                samples["timely_remaining_s"] = [round(row[0]) for row in db.execute(
                    "SELECT budget FROM events WHERE route=? AND provider=? AND outcome='timely' ORDER BY started DESC LIMIT 12", (route, provider))]
                recommendation = advise(samples)
                with db:
                    db.execute("INSERT INTO proposals VALUES(?,?,?,?,?)", (route,provider,time.time(),recommendation,json.dumps(samples)))
                    db.executemany("UPDATE events SET reviewed=1 WHERE route=? AND provider=? AND id=?",
                                   [(route,provider,event[0]) for event in batch])
        from learning.qwen_rules import review
        from learning.public_research import research
        public = research(db, time.time(), generate)
        topics = dict(readings=[(lesson["title"][:150], lesson["topic"]) for lesson in public["lessons"]],
                      principles=[p["idea"] for p in public["principles"]])
        review(db, DATA, time.time(), lambda samples, options: investment(samples, options, topics))
        report = dict(public_research=public, coverage_gaps=gaps, incidents_reviewed=db.execute("SELECT count(*) FROM events WHERE reviewed=1").fetchone()[0],
                      prospective=db.execute("SELECT provider,shadow,outcome,count(*) FROM events WHERE shadow IS NOT NULL GROUP BY provider,shadow,outcome").fetchall(),
                      control="shadow", model="Qwen2.5-1.5B-Instruct-Q4_K_M")
        with db:
            db.execute("INSERT INTO runs VALUES(?,?)",(time.time(),json.dumps(report)))
        print(json.dumps(report))


if __name__ == "__main__":
    try:
        audit()
    except Exception as exc:
        # Keep tracebacks in local stderr and publish only the error class to the owner.
        if HOME.is_dir():
            with closing(sqlite3.connect(HOME/"audit.sqlite3",timeout=3)) as db,db:
                db.execute("CREATE TABLE IF NOT EXISTS audit_errors(at REAL,category TEXT)")
                db.execute("INSERT INTO audit_errors VALUES(?,?)",(time.time(),type(exc).__name__))
        raise
