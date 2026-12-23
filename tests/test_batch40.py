"""Integration of the ninth pinned market through Engine and UniverseStrategy."""
from threading import Event, Lock
from unittest.mock import Mock

import pytest

from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.v2_engine import Engine
from test_entry_search40 import context, choose, NOW


@pytest.mark.parametrize("prior_fill,elapsed,expected", [
    (None, 2.0, 9),
    (3, 2.0, 8),
    (8, 2.0, 8),
    (None, 8.01, 8),
])
def test_pinned_ninth_after_primary_batch(tmp_path, monkeypatch, prior_fill, elapsed, expected):
    # Use the actual .40 selector, then pin exactly what the committee was given.
    state, catalog, _, peer, primary = context()
    rows = choose(state, catalog, primary)
    ninth = peer["market_key"]
    assert list(rows) == [*primary, ninth]
    assert rows[ninth]["search40"]["extra"] is True
    assert rows[ninth]["search40"]["execution_authority"] is False

    now = [NOW]
    authority = Mock(spec=NativeRehearsalAuthority)
    authority.directory = tmp_path.resolve()
    authority.scope = "owner"
    authority.operational = True
    authority.epoch_sha = "0"*64
    authority.clock = lambda: now[0]
    authority.executor = Mock()
    authority.executor.observe_expired.return_value = 0
    engine = object.__new__(Engine)
    engine.directory, engine._guard, engine.universe = tmp_path, Lock(), catalog
    engine.owner_exit_watch = Mock()
    engine.owner_exit_watch.pulse.return_value = None
    s = engine.universe_strategy = object.__new__(UniverseStrategy)
    s.engine, s.stop = engine, Event()
    s.native_committee_rows = ("77", rows)
    s.native_last_evaluated, s.native_cash_routes = {}, {}
    s.native_cooldown, s.native_retry = {}, {}
    s.native_rows = Mock(side_effect=AssertionError("pinned rows must not be reconstructed"))
    monkeypatch.setattr("backend.quant_context.consult", lambda *args: None)
    visited = []

    def step(auth, row, *, signal_cycle, news_fresh, execute):
        assert auth is authority and signal_cycle == "77" and news_fresh and execute
        assert row is rows[row["market_key"]]
        visited.append(row["market_key"])
        if len(visited) == 8:
            now[0] += elapsed
        return {"status": "native_rehearsal_fill" if len(visited) == prior_fill else "native_hold"}

    s.native_rehearsal_step = step
    report = engine.native_rehearsal_cycle(authority, signal_cycle="77", news_fresh=True,
                                           execute=True, limit=9)
    assert report["candidates"] == 9
    assert visited == list(rows)[:expected]
    assert [r["market"] for r in report["results"]] == visited
    assert not engine._guard.locked()
    s.native_rows.assert_not_called()
    authority.executor.execute.assert_not_called()
    authority.authorize.assert_not_called()
    if prior_fill:
        engine.owner_exit_watch.track.assert_called_once_with("77")
    else:
        engine.owner_exit_watch.track.assert_not_called()
    if expected == 9:
        assert report["results"][-1]["search40"] == rows[ninth]["search40"]
        assert not report["not_evaluated"]
    else:
        assert ninth not in s.native_last_evaluated
        assert report["not_evaluated"] == [{"market": ninth, "reason": "optional_scan_deferred"}]
