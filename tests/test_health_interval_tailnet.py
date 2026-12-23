from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
import sqlite3
import time
from scripts import health_interval as m

def test_gateway_offline_does_not_restart_paper_or_old_connector():
    local = dict(ai_engine_version="v", allocation_profile="autonomous_paper")
    with mock.patch.object(m, "config", side_effect=[local, {}]) as config, mock.patch.object(m, "ledger", return_value=dict(age_seconds=1, halted=False)), mock.patch.object(m, "qpu_health", return_value={"healthy": False}), mock.patch.object(m, "start_module") as start, mock.patch.object(m, "specialized_operation") as gate:
        report = m.sample({})
    assert config.call_args_list == [mock.call(m.LOCAL), mock.call(m.PUBLIC)]
    assert m.PUBLIC == m.configured_public()
    assert "pasarela_desconectada" in report["issues"]
    assert "qpu_observer_unhealthy" in report["issues"]
    assert not report["actions"]
    start.assert_not_called()
    gate.assert_not_called()

def test_redirect_refused_and_wrong_origin_not_requested():
    assert m.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid") is None
    with mock.patch.object(m, "build_opener") as opener:
        assert m.config("https://example.invalid") == {}
        opener.assert_not_called()

def test_config_rejects_mismatched_response_url():
    with mock.patch.object(m, "PUBLIC", "https://fixture.example.ts.net"), mock.patch.object(m, "build_opener") as opener:
        response = opener.return_value.open.return_value.__enter__.return_value
        response.geturl.return_value = "https://example.invalid"
        assert m.config(m.PUBLIC) == {}
        response.read.assert_not_called()

def test_health_ro_with_fresh_stale_and_missing_db():
    now=time.time()
    with TemporaryDirectory() as d:
        folder=Path(d)
        assert not m.qpu_health(folder, now)["healthy"]
        assert not (folder/"qpu-expansion.sqlite3").exists()
        with closing(sqlite3.connect(folder/"qpu-expansion.sqlite3")) as db, db:
            db.execute("CREATE TABLE expansion_stats(name TEXT, at REAL, body TEXT)")
            for name in ("study_health","ibm_cycle_health","dispatch_health"):
                db.execute("INSERT INTO expansion_stats VALUES(?,?,?)",(name,now-10,'{"state":"ok"}'))
        assert m.qpu_health(folder, now)["healthy"]
        with closing(sqlite3.connect(folder/"qpu-expansion.sqlite3")) as db, db:
            db.execute("UPDATE expansion_stats SET at=? WHERE name='study_health'",(now-301,))
        assert not m.qpu_health(folder, now)["healthy"]
