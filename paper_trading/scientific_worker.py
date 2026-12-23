"""One lazily started scientific worker per executor thread. A reader queue enforces a response deadline."""
import atexit
import json
import queue
import subprocess
import threading


class ScientificWorker:
    def __init__(self):
        self.lock = threading.Lock()
        self.process = None

    def _start(self, command, environment):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, encoding="utf-8", text=True,
                                        env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.responses = queue.Queue()
        stream = self.process.stdout
        responses = self.responses

        def read():
            try:
                for line in stream:
                    responses.put(line)
            finally:
                responses.put(None)

        threading.Thread(target=read, daemon=True, name="qunbit-scientific-output").start()

    def _stop(self):
        process = self.process
        self.process = None
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdin.close()
            process.stdout.close()

    def close(self):
        with self.lock:
            self._stop()

    def forecast(self, command, environment, request, timeout=40):
        line = json.dumps(request, allow_nan=False)
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                self._stop()
                self._start(command, environment)
            try:
                self.process.stdin.write(line + "\n")
                self.process.stdin.flush()
                try:
                    output = self.responses.get(timeout=timeout)
                except queue.Empty:
                    raise subprocess.TimeoutExpired(command, timeout) from None
                if output is None:
                    raise OSError("El analizador terminó sin devolver el pronóstico.")
                reply = json.loads(output)
                if "error" in reply:
                    raise ValueError("El analizador rechazó los datos de la solicitud.")
                return reply
            except (OSError, ValueError, subprocess.SubprocessError):
                self._stop()
                raise


_local = threading.local()


def current_worker():
    """Each pool thread owns its process, streams and failure recovery."""
    if not hasattr(_local, "worker"):
        _local.worker = ScientificWorker()
        atexit.register(_local.worker.close)
    return _local.worker
