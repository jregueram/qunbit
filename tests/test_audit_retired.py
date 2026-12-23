"""Retirement is durable and never disables writer safety."""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from types import SimpleNamespace
from contextlib import closing
import sqlite3
from scripts import maintenance_coordination as mc
from scripts.specialized_maintenance import specialized_operation
from backend.authority import exclusive

def call(folder, command, **kw):
    return mc.run(SimpleNamespace(directory=str(folder),command=command,**kw))

def test_retire_idle_lease_and_allow_specialist_without_slot():
    with TemporaryDirectory() as tmp:
        folder=Path(tmp)/"coord"
        call(folder,"initialize",note="before")
        rid=str(uuid4())
        assert call(folder,"claim",run_id=rid,slot=None)["acquired"]
        state=call(folder,"retire-audits",note="owner retired audits")
        assert state["ok"] and state["audits_retired"] and state["active"] is None
        assert call(folder,"claim",run_id=str(uuid4()),slot=None)["reason"]=="audit_retired"
        with specialized_operation(folder,"publish") as gate:
            assert gate.acquired
        with specialized_operation(folder,"owner",owner_manual=True) as gate:
            assert gate.acquired
        assert call(folder,"status")["operation"] is None
        assert call(folder,"retire-audits",note="repeat")["ok"]
        with closing(sqlite3.connect(folder/"journal.sqlite3")) as db:
            assert db.execute("SELECT state FROM runs WHERE id=?",(rid,)).fetchone()==("retired",)
            assert db.execute("SELECT count(*) FROM events WHERE kind='audit_retired'").fetchone()==(1,)

def test_retirement_cannot_bypass_os_lock_or_unresolved_operation():
    with TemporaryDirectory() as tmp:
        folder=Path(tmp)/"coord"
        call(folder,"initialize",note="before")
        with exclusive(folder):
            assert call(folder,"retire-audits",note="blocked")["reason"]=="maintenance_lock_busy"
        with closing(sqlite3.connect(folder/"journal.sqlite3")) as db,db:
            db.execute("INSERT INTO runs VALUES(?, -1, '', 'specialist', 1, 1, 1)",("run",))
            db.execute("INSERT INTO operations VALUES(?, ?, 'boot', 'needs_review', 1, 2, 1)",("op","run"))
        assert call(folder,"retire-audits",note="blocked")["reason"]=="unresolved_operation"
        with specialized_operation(folder,"must defer",owner_manual=True) as gate:
            assert not gate.acquired and gate.reason=="unresolved_operation"
