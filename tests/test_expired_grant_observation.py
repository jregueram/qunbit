
import json
import sqlite3
import tempfile
import types
from contextlib import closing,contextmanager
from pathlib import Path

from paper_trading import opportunity_recovery as recovery
from paper_trading.universe_strategy import UniverseStrategy
from backend.activity_outcomes import resolve_page

def grant():
    return dict(action="pass",at=100,market="gate:TEST_USDT",side="sell",
                evidence=dict(route="extended",expires=120),
                pretrade_consensus=dict(policy="hp-specialists-on-demand-v1",status="timely",
                    request_id="x",seq=8,proposal_hash="a"*64,expires=120))

@contextmanager
def fixture():
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp); j=p/"universe-strategy.sqlite3"; w=p/"paper_v2.sqlite3"; g=grant()
        @contextmanager
        def conn():
            with closing(sqlite3.connect(w)) as c,c:
                yield c
        with recovery.connection(j) as c:
            recovery.schema(c)
            c.execute("CREATE TABLE attempts(id TEXT PRIMARY KEY,market TEXT,job TEXT,side TEXT,at REAL,status TEXT,receipt TEXT)")
            c.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?)",("x","gate:TEST_USDT",None,"sell",100,"pending",
                json.dumps(dict(expires_at=120,qwen_final=g))))
        with conn() as c:
            c.execute("CREATE TABLE market_fills(request_id TEXT,origin TEXT,at REAL,receipt TEXT)")
        f=object.__new__(UniverseStrategy);f.path=j;f.clock=lambda:130;f.engine=types.SimpleNamespace(_conn=conn)
        yield p,j,conn,g,f

def test_idempotent_expiration_observation_and_actual_receipt_precedence():
    with fixture() as (p,j,conn,g,f):
        f.reconcile();f.reconcile()
        with recovery.connection(j) as c:
            assert c.execute("SELECT seq,state,at FROM opportunity_outcomes").fetchall()==[(8,"expired",130)]
        outcome=resolve_page(p,[("x",g)],130)[0]
        assert outcome["at"]==120 and outcome["observed_at"]==130
        with conn() as c:
            c.execute("INSERT INTO market_fills VALUES(?,?,?,?)",("x","automatic",115,
                json.dumps(dict(at="1970-01-01T00:01:55+00:00",committee=dict(qwen_final=g)))))
        assert resolve_page(p,[("x",g)],131)[0]["state"]=="filled"

def test_original_terminal_reason_is_not_rewritten():
    for state in ("requote","rejected"):
        with fixture() as (p,j,conn,g,f):
            with recovery.connection(j) as c:
                recovery.record_outcome(c,"x",g,105,state,"first reason")
            f.reconcile();f.reconcile()
            with recovery.connection(j) as c:
                assert c.execute("SELECT state,at,reason FROM opportunity_outcomes").fetchall()==[(state,105,"first reason")]
            assert resolve_page(p,[("x",g)],130)[0]["state"]==state

def test_live_grant_is_not_expired_by_earlier_attempt_deadline():
    with fixture() as (p,j,conn,g,f):
        with recovery.connection(j) as c:
            c.execute("UPDATE attempts SET receipt=?",(json.dumps(dict(expires_at=110,qwen_final=g)),))
        f.clock=lambda:115;f.reconcile()
        with recovery.connection(j) as c:
            assert c.execute("SELECT count(*) FROM opportunity_outcomes").fetchone()[0]==0

def test_quote_first_expiry_keeps_observation_until_grant_expires():
    with fixture() as (p,j,conn,g,f):
        with recovery.connection(j) as c:
            c.execute("UPDATE attempts SET receipt=?",(json.dumps(dict(expires_at=110,qwen_final=g)),))
        f.clock=lambda:115;f.reconcile()
        with recovery.connection(j) as c:
            assert c.execute("SELECT status FROM attempts").fetchone()[0]=="pending"
            assert c.execute("SELECT count(*) FROM opportunity_outcomes").fetchone()[0]==0
        f.clock=lambda:121;f.reconcile();f.reconcile()
        with recovery.connection(j) as c:
            assert c.execute("SELECT status FROM attempts").fetchone()[0]=="expired"
            assert c.execute("SELECT seq,state,at FROM opportunity_outcomes").fetchall()==[(8,"expired",121)]
