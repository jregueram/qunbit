"""Coalesce new financial exports and QPU journal writes outside the paper engine thread."""
from contextlib import closing
import sqlite3
import logging
import threading
import time
from pathlib import Path
from learning import autonomous_optimizer, qwen_dispatch_audit


class ContinuousLearning:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.stop = threading.Event()
        self.observation = ('starting',None)
        self.ai_observation = ('starting', None, None)
        self.thread = threading.Thread(target=self.run, name="qunbit-continuous-learning",daemon=True)

    def review_proposals(self):
        from learning.qwen_proposal_review import close_expired_pretrades, step
        worker_started = time.time()
        next_cleanup = time.monotonic()
        while not self.stop.is_set():
            try:
                if next_cleanup is not None and time.monotonic() >= next_cleanup:
                    next_cleanup = time.monotonic() + 60
                    _, deadline = close_expired_pretrades(self.directory, time.time(), worker_started)
                    next_cleanup = (None if deadline is None else
                                    time.monotonic() + max(1, min(60, deadline - time.time())))
                if step(self.directory):
                    continue
            except Exception:
                logging.getLogger(__name__).exception("Error al revisar una propuesta paper")
            self.stop.wait(2)

    def inputs(self):
        signature = []
        # Market ticks also write these databases. Wake on completed work and
        # closed paper evaluations, rather than on every change to a WAL file.
        queries = [
            ("qpu-evidence.sqlite3","SELECT status,count(*),max(completed) FROM jobs GROUP BY status"),
            ("belenos-live.sqlite3","SELECT state,count(*),max(started) FROM submissions GROUP BY state"),
            ("belenos-live.sqlite3","SELECT provider,state,count(*),max(started) FROM provider_submissions GROUP BY provider,state"),
            ("qpu-multiproveedor/evidence.sqlite3","SELECT provider,state,count(*),max(received) FROM work GROUP BY provider,state"),
            ("quafu-sqc.sqlite3","SELECT state,count(*),max(received) FROM work GROUP BY state"),
            ("universe-strategy.sqlite3","SELECT max(exit_at) FROM entry_probes"),
        ]
        for name,query in queries:
            path=self.directory/name
            if not path.exists():
                signature.append(None)
                continue
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
                signature.append(db.execute(query).fetchall())
        for path in (self.directory/"operaciones_qunbit.json",autonomous_optimizer.ROOT/"operaciones_qunbit.json",
                     self.directory/"operaciones_qunbit_usd_usdt.json",autonomous_optimizer.ROOT/"operaciones_qunbit_usd_usdt.json"):
            try:
                entry=path.stat()
                signature.append((entry.st_mtime_ns,entry.st_size))
            except FileNotFoundError:
                signature.append(None)
        return tuple(signature)

    def run(self):
        previous=None
        while not self.stop.is_set():
            try:
                current=self.inputs()
                checked=time.time()
                if current!=previous:
                    self.observation=('analyzing',checked)
                    autonomous_optimizer.cycle(autonomous_optimizer.ROOT,self.directory,continuous=True)
                    if self.directory == qwen_dispatch_audit.DATA.resolve() and qwen_dispatch_audit.legacy_available():
                        qwen_dispatch_audit.audit()
                    previous=current
                self.observation=('watching',checked)
            except Exception:
                self.observation=('retrying',time.time())
                logging.getLogger(__name__).exception("Error en el aprendizaje continuo")
            self.stop.wait(10)

    def status(self):
        state,checked=self.observation
        if self.stop.is_set() or not self.thread.is_alive():
            state='stopped'
        ai_state, ai_checked, ai_error = self.ai_observation
        ai_thread = getattr(self, "ai_thread", None)
        if self.stop.is_set() or ai_thread is None or not ai_thread.is_alive():
            ai_state = "stopped"
        return dict(state=state, checked=checked,
                    cooperative=dict(state=ai_state, checked=ai_checked, error=ai_error))

    def observe_ai(self, state, error):
        self.ai_observation = (state, time.time(), error)

    def start(self):
        self.thread.start()

        from learning.ai_cooperative_learning import worker

        self.ai_thread = threading.Thread(
            target=worker,
            args=(self.directory, self.stop, self.observe_ai),
            name="qunbit-ai-learning",
            daemon=True
        )

        self.ai_thread.start()
        from agents.role_advisory import worker as role_worker
        self.role_thread = threading.Thread(target=role_worker, args=(self.directory,self.stop),
                                            name="qunbit-agent-advisory",daemon=True)
        self.role_thread.start()
        if self.directory == qwen_dispatch_audit.DATA.resolve():
            # One isolated paper-only study. Own calendar, DB and cross-process guard.
            from learning.netprob_study import worker as netprob_worker
            self.netprob_thread = threading.Thread(target=netprob_worker,
                args=(self.directory, self.stop), name="qunbit-shadow-btcusd", daemon=True)
            self.netprob_thread.start()
            self.proposal_thread=threading.Thread(target=self.review_proposals, name="qunbit-qwen-proposals",daemon=True)
            self.proposal_thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=3)

        if hasattr(self, "ai_thread"):
            self.ai_thread.join(timeout=3)
        if hasattr(self, "role_thread"):
            self.role_thread.join(timeout=3)
        if hasattr(self, "netprob_thread"):
            self.netprob_thread.join(timeout=3)
