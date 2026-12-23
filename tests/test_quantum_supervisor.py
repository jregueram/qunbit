from contextlib import contextmanager, closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend import quantum_supervisor as qs


def gate_factory(acquired):
    @contextmanager
    def gate(path, kind):
        yield SimpleNamespace(acquired=acquired)
    return gate


def fixture(tmp_path, state="completed", remote="id"):
    for name, table, col in qs.JOURNALS:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f"CREATE TABLE {table}(state TEXT, {col} TEXT)")
            db.execute(f"INSERT INTO {table} VALUES (?,?)", (state, remote))


def make(tmp_path, child, allowed=True, checked=True):
    clock = Mock(return_value=100)
    start = Mock(return_value=Mock())
    s = qs.Supervisor(tmp_path, child, starter=start, stopper=Mock(),
                      admission=gate_factory(allowed), check=Mock(return_value=checked),
                      clock=clock)
    clock.return_value=116
    return s, start, clock


def test_dead_owned_worker_recovers_once(tmp_path):
    child=Mock()
    child.poll.return_value=1
    s, start, clock=make(tmp_path, child)
    start.return_value.poll.return_value=None
    s.step()
    s.step()
    start.assert_called_once_with(tmp_path)
    assert s.child is start.return_value


def test_live_worker_not_restarted_even_if_stale(tmp_path):
    child=Mock()
    child.poll.return_value=None
    s,start,clock=make(tmp_path,child)
    clock.return_value=10000
    s.step()
    start.assert_not_called()


def test_publication_defers_recovery(tmp_path):
    child=Mock()
    child.poll.return_value=1
    s,start,clock=make(tmp_path,child,allowed=False)
    s.step()
    start.assert_not_called()
    s.check.assert_not_called()


def test_uncertain_reservations_defer(tmp_path):
    child=Mock()
    child.poll.return_value=1
    s,start,clock=make(tmp_path,child,checked=False)
    s.step()
    start.assert_not_called()


def test_failed_spawn_backoff_is_bounded(tmp_path):
    child=Mock()
    child.poll.return_value=1
    s,start,clock=make(tmp_path,child)
    start.return_value=None
    for i in range(10):
        clock.return_value=1000+i*1000
        s.step()
    assert s.delay==300 and start.call_count==10


def test_shutdown_prevents_spawn(tmp_path):
    child=Mock()
    child.poll.return_value=1
    s,start,clock=make(tmp_path,child)
    s.close()
    s.step()
    s.stopper.assert_called_once_with(child)
    start.assert_not_called()


def test_known_reservations(tmp_path):
    fixture(tmp_path)
    assert qs.reservations_safe(tmp_path)


def test_unknown_submission_is_not_replayed(tmp_path):
    fixture(tmp_path, "unknown", None)
    assert not qs.reservations_safe(tmp_path)


def test_pending_identified_job_can_be_polled(tmp_path):
    fixture(tmp_path, "pending", "existing")
    assert qs.reservations_safe(tmp_path)


def test_missing_or_unreadable_journal_fails_closed(tmp_path):
    assert not qs.reservations_safe(tmp_path)


def test_non_authority_does_not_spawn(tmp_path):
    with patch.object(qs.quantum_observer, "start") as launch:
        assert qs.start(tmp_path/"other", tmp_path) is None
        launch.assert_not_called()
