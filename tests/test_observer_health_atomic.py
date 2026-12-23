import errno
import json
import os
from concurrent.futures import Future
from unittest.mock import patch
import pytest
from engines.quantum import observer_health as h
from engines.quantum import free_pool

def test_transient_share_conflict_preserves_atomic_status(tmp_path):
    p=tmp_path/"status.json"
    p.write_text('{"old":1}')
    original=os.replace
    calls=[]
    def replace(src,dst):
        calls.append(src)
        if len(calls)<3:
            assert json.loads(p.read_text())=={"old":1}
            raise PermissionError(errno.EACCES,"test share")
        return original(src,dst)
    with patch.object(h.os,"replace",side_effect=replace):
        h.atomic_json(p,{"new":2},sleep=lambda _:None)
    assert len(calls)==3 and len(set(calls))==1
    assert json.loads(p.read_text())=={"new":2}
    assert not list(tmp_path.glob("*.tmp"))

def test_persistent_failure_preserves_previous_receipt(tmp_path):
    p=tmp_path/"status.json"
    p.write_text('{"receipt":"original"}')
    with patch.object(h.os,"replace",side_effect=PermissionError(errno.EACCES,"test")) as r:
        with pytest.raises(PermissionError):
            h.atomic_json(p,{"new":2},sleep=lambda _:None)
    assert r.call_count==3 and json.loads(p.read_text())=={"receipt":"original"}
    assert not list(tmp_path.glob("*.tmp"))

def test_nontransient_replace_not_retried(tmp_path):
    p=tmp_path/"status.json"
    with patch.object(h.os,"replace",side_effect=OSError(errno.ENOSPC,"test")) as r:
        with pytest.raises(OSError):
            h.atomic_json(p,{"new":2},sleep=lambda _:None)
    assert r.call_count==1

def test_market_failure_is_sanitized_and_later_success_keeps_last_error(tmp_path):
    f=Future()
    f.set_exception(RuntimeError("private credential example"))
    assert not h.settle_market(tmp_path,f,lambda:12)
    p=tmp_path/"quantum-observer-market-last-error.json"
    assert json.loads(p.read_text())=={"component":"market","state":"error","at":12.0,"error_class":"RuntimeError"}
    assert "credential" not in p.read_text()
    g=Future();g.set_result(None)
    assert h.settle_market(tmp_path,g,lambda:13)
    assert json.loads((tmp_path/"quantum-observer-market.json").read_text())["state"]=="ok"
    assert p.exists()

def test_pending_future_is_not_cancelled_or_read(tmp_path):
    f=Future()
    assert not h.settle_market(tmp_path,f)
    assert not f.done() and not list(tmp_path.iterdir())

def test_watch_failure_nonfatal_and_receipt_preserved(tmp_path):
    p=tmp_path/free_pool.STATUS_FILE
    p.write_text('{"previous_receipt":true}')
    def broken(*args):raise PermissionError(errno.EACCES,"private example")
    assert not h.publish_watch(tmp_path,[],broken,lambda:12)
    assert json.loads(p.read_text())=={"previous_receipt":True}
    assert h.publish_watch(tmp_path,[],free_pool.publish,lambda:13)
    assert json.loads(p.read_text())["mode"]=="shadow"
    assert json.loads((tmp_path/"quantum-observer-publication-last-error.json").read_text())["error_class"]=="PermissionError"

def test_diagnostic_failure_does_not_stop_observer(tmp_path):
    with patch.object(h,"atomic_json",side_effect=PermissionError):
        assert not h.note(tmp_path,"market","running",clock=lambda:12)
