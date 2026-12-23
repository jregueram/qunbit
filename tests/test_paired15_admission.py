"""Simulated clocks, books and transport. Never touches a workstation journal."""
from concurrent.futures import Future
from contextlib import closing
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from learning import paired15
from learning.timed_probes import observe
from paper_trading import native_l2_depth88 as depth
from paper_trading import network141 as net
from paper_trading.native_currency import NativeInputError
from tests.test_paired15 import snapshot
from tests.test_shadow_books import ROW


@pytest.fixture(autouse=True)
def isolated_network(monkeypatch):
    monkeypatch.setattr(net,"_samples",{})
    monkeypatch.setattr(net,"monotonic",lambda:100.)
    monkeypatch.setattr(paired15,"fetch_one",lambda *_:pytest.fail("real REST"))
    monkeypatch.setattr(paired15.shadow_books,"fetch",lambda *_:pytest.fail("real WS"))


def stale_window():
    for _ in range(2):
        net.record("kraken",.1,True)
        net.record_stale("kraken",.12)


def test_stale_is_still_a_failure_for_every_trading_caller():
    with patch.object(depth,"_read",side_effect=[object(),object(),
            NativeInputError("native_stale"),NativeInputError("native_stale")]):
        depth.fetch_l2(ROW)
        depth.fetch_l2(ROW)
        for _ in range(2):
            with pytest.raises(NativeInputError,match="native_stale"):
                depth.fetch_l2(ROW)
    before=net.profile("kraken")
    assert set(before)=={"n","failures","median_ms","jitter_ms","reserve_s"}
    assert before["n"]==4 and before["failures"]==2
    assert net.only_stale("kraken",before)
    assert net.entry_budget("kraken")==60-before["reserve_s"]
    assert net.profile("kraken")==before


@pytest.mark.parametrize("failure",[OSError("HTTP 429"),TimeoutError(),
                                    NativeInputError("future_timestamp"),NativeInputError("provider_depth_missing")])
def test_mixed_failures_block_even_at_deadline(failure):
    stale_window()
    with patch.object(depth,"_read",side_effect=failure),pytest.raises(type(failure)):
        depth.fetch_l2(ROW)
    assert not net.only_stale("kraken",net.profile("kraken"))
    with closing(paired15.Collector(None)) as worker:
        assert worker._admit("kraken",13000,12900,0)==(False,False)


def test_recent_success_and_transport_headroom_required():
    stale_window()
    with patch.object(net,"monotonic",return_value=161.):
        assert not net.only_stale("kraken",net.profile("kraken"))
    net.record("kraken",.51,True)
    assert not net.only_stale("kraken",net.profile("kraken"))


def test_last_chance_only_for_first_attempt_bounded_by_existing_worker():
    stale_window()
    u=SimpleNamespace(native_reference=lambda *_:ROW)
    with closing(sqlite3.connect(":memory:")) as db,closing(paired15.Collector(u)) as worker:
        worker.next_snapshot=99999
        observe(db,snapshot())
        event=Future()
        event.set_exception(NativeInputError("native_stale"))
        with patch.object(worker.pool,"submit",return_value=event) as submit:
            worker.tick(db,12990)
            assert submit.call_count==0
            assert db.execute("select tries,reason from paired15").fetchone()==(0,"rest_stale_pressure")
            worker.tick(db,13000)
            assert submit.call_count==1 and submit.call_args.args==(paired15.fetch_one,ROW)
            assert worker.not_before["kraken"]==13025
            worker.tick(db,13001)
            worker.tick(db,13012)
            worker.tick(db,13026)
            assert submit.call_count==1
            assert db.execute("select measured,tries,reason from paired15").fetchone()==(None,1,"native_stale")


def test_last_chance_does_not_bypass_quiet_period_or_retries():
    stale_window()
    with closing(paired15.Collector(None)) as worker:
        assert worker._admit("kraken",12994,12900,0)==(False,False)
        assert worker._admit("kraken",13000,12900,1)==(False,False)
        assert worker._admit("kraken",13014,12900,0)==(False,False)
        net.record("kraken",.1,False)
        assert worker._admit("kraken",13000,12900,0)==(False,False)


def test_transport_failure_preserves_full_backoff():
    stale_window()
    u=SimpleNamespace(native_reference=lambda *_:ROW)
    with closing(sqlite3.connect(":memory:")) as db,closing(paired15.Collector(u)) as worker:
        worker.next_snapshot=99999
        observe(db,snapshot())
        event=Future()
        event.set_exception(OSError("HTTP 429"))
        with patch.object(worker.pool,"submit",return_value=event) as submit:
            worker.tick(db,13000)
            worker.tick(db,13001)
            assert worker.not_before["kraken"]==13061
            assert worker._admit("kraken",13060,12950,0)==(False,False)
            assert submit.call_count==1


@pytest.mark.parametrize("error,reason",[(None,"ws_empty"),(OSError("down"),"ws_unavailable"),
                                         (NativeInputError("snapshot_rate_limit"),"ws_rate_limit")])
def test_batch_deferral_is_visible_and_never_counts_a_fill(error,reason):
    u=SimpleNamespace(native_reference=lambda *_:ROW)
    with closing(sqlite3.connect(":memory:")) as db,closing(paired15.Collector(u)) as worker:
        observe(db,snapshot())
        event=Future()
        if error is None:
            event.set_result([])
        else:
            event.set_exception(error)
        with patch.object(worker.pool,"submit",return_value=event) as submit:
            worker.tick(db,12910)
            worker.tick(db,12911)
            assert submit.call_count==1
            assert db.execute("select reason,measured,tries from paired15").fetchone()==(reason,None,0)
            assert db.execute("select count(exited) from timed_probes").fetchone()==(0,)
            assert worker.next_snapshot==(12926 if reason=="ws_rate_limit" else 12975)
