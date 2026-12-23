"""Atomic observer status and sanitized local diagnostics; no provider calls."""
import errno
import json
import logging
import os
from pathlib import Path
import tempfile
import time

LOG = logging.getLogger(__name__)
COMPONENTS = {"market", "publication"}
STATES = {"running", "ok", "error", "busy_over_300s"}

def atomic_json(path, payload, *, attempts=3, sleep=time.sleep):
    path = Path(path)
    if attempts < 1:
        raise ValueError("attempts")
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=path.name+".", suffix=".tmp",
                                         dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(attempts):
            try:
                os.replace(temp, path)
                return
            except OSError as exc:
                transient = (exc.errno in (errno.EACCES, errno.EAGAIN, errno.EPERM)
                             or getattr(exc, "winerror", None) in (5, 32, 33))
                if not transient or attempt+1 == attempts:
                    raise
                sleep(0.05 * (attempt+1))
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                LOG.warning("observer temporary cleanup failed")

def note(directory, component, state, error=None, *, clock=time.time):
    if component not in COMPONENTS or state not in STATES:
        raise ValueError("unknown observer diagnostic")
    record = {"component": component, "state": state, "at": float(clock())}
    if error is not None:
        kind = type(error).__name__
        record["error_class"] = kind if kind.isascii() and kind.isidentifier() and len(kind)<=80 else "Exception"
    path = Path(directory) / ("quantum-observer-"+component+".json")
    try:
        if error is not None:
            atomic_json(path.with_name(path.stem+"-last-error.json"), record)
        atomic_json(path, record)
        return True
    except OSError:
        LOG.warning("observer diagnostic write failed (%s)", component)
        return False

def settle_market(directory, future, clock=time.time):
    if not future.done():
        return False
    try:
        future.result()
    except Exception as error:
        note(directory, "market", "error", error, clock=clock)
        return False
    note(directory, "market", "ok", clock=clock)
    return True

def publish_watch(directory, rows, publisher, clock=time.time):
    try:
        publisher(directory, rows)
    except OSError as error:
        note(directory, "publication", "error", error, clock=clock)
        return False
    note(directory, "publication", "ok", clock=clock)
    return True
