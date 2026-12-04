"""Freeze and compare local model opinions without placing orders or replaying stale prices."""
from contextlib import closing
import json
import sqlite3
import time
from backend.qwen_peer import expiry as evidence_expiry, reconcile


def decide(facts):
    from learning.qwen_dispatch_audit import generate
    prompt = ("<|im_start|>system\nReview this paper trade using only its supplied market, fees, "
              "risk-sized quantity and physical measurements. PASS means keep the engine proposal; "
              "WAIT means abstain. Consider device_opinions when provided, but judge the evidence "
              "independently: multiple devices can run the same model. Your opinion is measured prospectively."
              "<|im_end|>\n<|im_start|>user\n" + json.dumps(facts, ensure_ascii=True)
              + "<|im_end|>\n<|im_start|>assistant\n")
    return generate(prompt, ["PASS", "WAIT"])


def step(directory, infer=decide, clock=time.time):
    path = directory / "qwen-final.sqlite3"
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='decision_history'").fetchone():
            return False
        from learning.qwen_cost_experiment import operation_memory
        def informed(facts):
            memory=operation_memory(directory,facts)
            if memory is not None:
                facts=dict(facts,paper_memory=memory)
                with db:
                    db.execute("""CREATE TABLE IF NOT EXISTS hp_input_memory(
                        market TEXT,at REAL,side TEXT,context TEXT,PRIMARY KEY(market,at,side))""")
                    key=(facts["market"],facts["at"],facts["side"])
                    db.execute("INSERT OR IGNORE INTO hp_input_memory VALUES(?,?,?,?)",(*key,json.dumps(memory)))
                    facts["paper_memory"]=json.loads(db.execute(
                        "SELECT context FROM hp_input_memory WHERE market=? AND at=? AND side=?",key).fetchone()[0])
            return infer(facts)
        if reconcile(db,informed,clock):
            return True
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS model_reviews(
                seq INTEGER PRIMARY KEY, started REAL, finished REAL, expires REAL,
                state TEXT, opinion TEXT, policy TEXT NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            now=clock()
            db.execute("UPDATE model_reviews SET state='interrupted' WHERE state='running' AND started<?",(now-210,))
            row=db.execute("""SELECT rowid,body FROM decision_history WHERE rowid >
                (SELECT coalesce(max(seq),0) FROM model_reviews) ORDER BY rowid LIMIT 1""").fetchone()
            if not row:
                return False
            seq,body=row
            facts=json.loads(body)
            evidence=facts.get("evidence") or {}
            expiry=evidence_expiry(facts)
            state="running" if evidence and facts["at"]<=now<expiry else "expired"
            db.execute("INSERT INTO model_reviews VALUES(?,?,NULL,?,?,NULL,?)",(seq,now,expiry,state,"shadow-v2-paper-memory"))
        if state=="running":
            try:
                opinion=informed(facts)
                if opinion not in ("PASS","WAIT"):
                    raise ValueError("Invalid opinion")
                finished=clock()
                state="timely" if now<=finished<expiry else "late"
            except Exception:
                finished,state,opinion=clock(),"failed",None
            with db:
                db.execute("UPDATE model_reviews SET finished=?,state=?,opinion=? WHERE seq=?",(finished,state,opinion,seq))
        return True
