
"""Lifecycle management for Qunbit child processes."""

import atexit
import os
import subprocess
import threading
import logging

LOCK = threading.RLock()
PROCESSES = []
CLOSING = False

LOG = logging.getLogger(__name__)


def spawn(*args, **kwargs):
    global CLOSING

    with LOCK:
        if CLOSING:
            raise RuntimeError("Qunbit is shutting down")

        process = subprocess.Popen(*args, **kwargs)
        PROCESSES.append(process)

        return process


def shutdown():
    global CLOSING

    with LOCK:
        if CLOSING:
            return

        CLOSING = True
        processes = list(reversed(PROCESSES))
        PROCESSES.clear()

    for process in processes:
        try:
            if process.poll() is not None:
                continue

            if os.name == "nt":
                result = subprocess.run(
                    [
                        "taskkill.exe",
                        "/PID", str(process.pid),
                        "/T"
                    ],
                    capture_output=True,
                    timeout=8,
                    creationflags=subprocess.CREATE_NO_WINDOW
                )

                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    subprocess.run(
                        [
                            "taskkill.exe",
                            "/F",
                            "/T",
                            "/PID", str(process.pid)
                        ],
                        capture_output=True,
                        timeout=10,
                        creationflags=subprocess.CREATE_NO_WINDOW
                    )

            else:
                process.terminate()

                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()

        except Exception:
            LOG.exception(
                "Failed to stop process %s",
                process.pid
            )


atexit.register(shutdown)
