"""Scheduler, rearmado causal y liquidez observada en un directorio temporal."""

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from unittest.mock import patch

from paper_trading.v2_engine import Engine
from paper_trading.v2_market import BAR_SECONDS
from tests.test_v2_engine import Advisor, Frames


class QuietStream(Frames):
    def __init__(self):
        super().__init__()
        self.changed = threading.Event()
        self.frame = super().snapshot()
        self.changed.set()

    def latest(self):
        return self.frame.copy()

    def snapshot(self):
        return self.latest()


class Continuity(unittest.TestCase):
    def test_worker_recovers_if_incident_log_temporarily_unwritable(self):
        with tempfile.TemporaryDirectory() as path:
            stream, adviser = QuietStream(), Advisor()
            engine = Engine(
                path, adviser, feed=stream, interval=1, clock=lambda: stream.now
            )
            real_latest, real_conn = stream.latest, engine._conn
            unavailable = threading.Event()
            interrupted = threading.Event()

            def latest():
                if not interrupted.is_set():
                    interrupted.set()
                    unavailable.set()
                    raise TimeoutError("Fallo de fuente controlado")
                return real_latest()

            def connection(write=False):
                if write and unavailable.is_set():
                    unavailable.clear()
                    raise sqlite3.OperationalError("Incidente de escritura temporal")
                return real_conn(write)

            with (
                patch.object(engine, "_conn", connection),
                patch.object(stream, "latest", latest),
            ):
                engine.start()
                try:
                    self.await_result(
                        lambda: engine.state()["fill_count"] == 4,
                        "El escritor sobrevivió al primer incidente",
                    )
                finally:
                    engine.close()

    def test_idle_worker_uses_new_advice_and_expired_rotation_without_operator(self):
        with tempfile.TemporaryDirectory() as path:
            stream, adviser = QuietStream(), Advisor()
            engine = Engine(
                path, adviser, feed=stream, interval=1, clock=lambda: stream.now
            )
            engine.start()
            try:
                self.await_result(
                    lambda: engine.state()["fill_count"] == 4,
                    "Compra en el primer libro disponible",
                )
                adviser.intent = "sell"
                stream.now += 1
                # Another genuine event on BTC drives research once. The tape then stays still.
                stream.frame["BTC"] = Frames.snapshot(stream)["BTC"]
                stream.changed.set()
                self.await_result(
                    lambda: any(
                        "rotation_limit" in row[0] for row in self.decisions(engine)
                    ),
                    "El veto de rotación se aplicó al cambio de señal",
                )
                stream.now += 15
                self.await_result(
                    lambda: engine.state()["fill_count"] == 8,
                    "La espera de 15 segundos terminó sin tocar pausa/reanudar",
                )
                with engine._conn() as db:
                    fills = db.execute(
                        "SELECT count(*),count(DISTINCT asset||book_key) FROM fills"
                    ).fetchone()
                    self.assertEqual(tuple(fills), (8, 8))
            finally:
                engine.close()

    @staticmethod
    def decisions(engine):
        with engine._conn() as db:
            return db.execute(
                "SELECT decisions FROM cycles ORDER BY id DESC LIMIT 10"
            ).fetchall()

    def await_result(self, condition, message):
        end = time.monotonic() + 7
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(0.045)
        self.fail(message)

    def test_consumed_ask_survives_opposite_fill_and_releases_only_after_withdrawal(
        self,
    ):
        with tempfile.TemporaryDirectory() as path:
            frames, adviser = Frames(), Advisor()
            frames.depth = Decimal("0.001")

            def open_engine():
                return Engine(path, adviser, feed=frames, clock=lambda: frames.now)

            e = open_engine()

            def step(seconds=1):
                frames.now += seconds
                return e.step()

            step()
            adviser.intent = "sell"
            step()
            adviser.intent = "buy"
            self.assertEqual(step(16)["decisions"]["BTC"], "filled")
            # Upgrade a copy of the old schema: a journaled fill still consumes
            # its side even if the latest transaction was in the opposite direction.
            with e._conn(True) as db:
                db.execute("DROP TABLE spent_levels")
                db.execute("DELETE FROM stats_migrations WHERE version=4")
            e = open_engine()
            # The ask looked identical throughout; a sell at the bid cannot replenish it.
            self.assertEqual(step(16)["decisions"]["BTC"], "waiting_new_liquidity")
            # A better ask may hide the original level behind it.
            frames.mid["BTC"] -= 1
            step()
            frames.mid["BTC"] += 1
            self.assertEqual(step()["decisions"]["BTC"], "waiting_new_liquidity")
            frames.mid["BTC"] += 1
            frames.age = -1
            step()
            frames.age = 65
            step()
            frames.age = 0
            frames.mid["BTC"] -= 1
            self.assertEqual(step()["decisions"]["BTC"], "waiting_new_liquidity")
            # A worse best ask proves the consumed ask disappeared. Observe it
            # without a buy first, then reopen the engine before the old price returns.
            e.halt()
            frames.mid["BTC"] += 1
            step()
            e = open_engine()
            e.resume()
            frames.mid["BTC"] -= 1
            self.assertEqual(step()["decisions"]["BTC"], "filled")

    def test_idle_ohlc_expiry_renewal_quote_expiry_and_exact_replay(self):
        def replay(path):
            stream, adviser = QuietStream(), Advisor()
            stream.now = stream.now // BAR_SECONDS * BAR_SECONDS + BAR_SECONDS - 4
            stream.frame = Frames.snapshot(stream)
            e = Engine(path, adviser, feed=stream, clock=lambda: stream.now)
            e._refresh_bars()

            def tick():
                e._tick(async_advice=True, sample=stream.latest(), clock_only=True)

            def trace():
                with e._conn() as db:
                    return [
                        tuple(row)
                        for row in db.execute(
                            "SELECT c.id,c.at,c.decisions,s.candidates,s.report FROM cycles c JOIN scans s ON c.id=s.cycle ORDER BY c.id"
                        )
                    ]

            tick()
            e._evaluate(1)
            e._advice = (1, stream.now)
            tick()
            self.assertEqual(e.state()["fill_count"], 4)
            # The post-fill balances get one re-evaluation; the timer cannot
            # count the exact same inputs again.
            tick()
            before = trace()
            for _ in range(10):
                tick()
            self.assertEqual(trace(), before)
            stream.now += 35
            tick()
            expired = trace()[-1]
            self.assertEqual(expired[3], 0)
            self.assertEqual(json.loads(expired[4])["BTC"]["history"]["bars"], 0)
            e._refresh_bars()
            tick()
            renewed = trace()[-1]
            self.assertGreater(renewed[3], 0)
            self.assertGreater(json.loads(renewed[4])["BTC"]["history"]["bars"], 0)
            retained_fills = e.state()["fill_count"]
            stream.now += 30  # quote >60s; even with updated OHLC, no executable quote
            tick()
            self.assertEqual(
                set(json.loads(trace()[-1][2]).values()), {"stale_portfolio_valuation"}
            )
            self.assertEqual(e.state()["fill_count"], retained_fills)
            snapshot = trace()
            stream.now -= 10
            with self.assertRaisesRegex(ValueError, "reloj local retrocedió"):
                tick()
            self.assertEqual(trace(), snapshot)
            e._verify()
            return snapshot

        with (
            tempfile.TemporaryDirectory() as first,
            tempfile.TemporaryDirectory() as second,
        ):
            self.assertEqual(replay(first), replay(second))


if __name__ == "__main__":
    unittest.main()
