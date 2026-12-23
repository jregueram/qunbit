
"""Shared inference resource gate for Qunbit."""

import os
import time
import threading
from pathlib import Path
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[2]
LOCKFILE = ROOT / "data" / "ai-compute.lock"

class FairSlot:
    """FIFO inside the HP process, retaining the cross-process OS fence."""
    def __init__(self):
        from collections import deque
        self.cv=threading.Condition()
        self.queue=deque()
        self.busy=False
    def acquire(self,timeout=120):
        ticket=object();deadline=time.monotonic()+max(0,timeout)
        with self.cv:
            self.queue.append(ticket)
            while self.busy or self.queue[0] is not ticket:
                left=deadline-time.monotonic()
                if left<=0:
                    self.queue.remove(ticket);self.cv.notify_all();return False
                self.cv.wait(left)
            self.queue.popleft();self.busy=True;return True
    def release(self):
        with self.cv:
            self.busy=False;self.cv.notify_all()

LOCAL_LOCK = FairSlot()


class ComputeBusy(TimeoutError):
    """All Qunbit inference routes share the same busy HP slot."""


@contextmanager
def compute_slot(timeout=120):
    deadline = time.monotonic() + timeout

    if not LOCAL_LOCK.acquire(timeout=timeout):
        raise ComputeBusy("Local AI compute busy")

    try:
        LOCKFILE.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        with LOCKFILE.open("a+b") as handle:

            handle.seek(0, 2)

            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()

            acquired = False

            while not acquired:
                handle.seek(0)

                try:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(
                            handle.fileno(),
                            msvcrt.LK_NBLCK,
                            1
                        )
                    else:
                        import fcntl

                        fcntl.flock(
                            handle,
                            fcntl.LOCK_EX | fcntl.LOCK_NB
                        )

                    acquired = True

                except OSError:
                    if time.monotonic() >= deadline:
                        raise ComputeBusy(
                            "Shared AI compute busy"
                        )

                    time.sleep(0.5)

            try:
                yield

            finally:
                handle.seek(0)

                if os.name == "nt":
                    msvcrt.locking(
                        handle.fileno(),
                        msvcrt.LK_UNLCK,
                        1
                    )
                else:
                    fcntl.flock(
                        handle,
                        fcntl.LOCK_UN
                    )

    finally:
        LOCAL_LOCK.release()


def run_legacy_inference(args, *, timeout, **options):
    """Serialize optional llama.cpp work with Ollama and share one overall deadline."""
    import subprocess
    end=time.monotonic()+timeout
    with compute_slot(timeout=timeout):
        remaining=end-time.monotonic()
        if remaining<=0:
            raise ComputeBusy("Tiempo de inferencia agotado")
        return subprocess.run(args,timeout=remaining,**options)
