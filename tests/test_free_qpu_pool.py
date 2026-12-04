import errno
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from engines.quantum import free_pool as pool
from engines.quantum import strategic

SPEC = {
    "energies": [1, 0, 0.6, 0.8],
    "gamma": 2.0,
    "beta": 0.2,
    "probabilities": [0.05, 0.8, 0.1, 0.05],
}


class Bench:
    def __init__(self, name="physical", barrier=None):
        self.name = name
        self.barrier = barrier
        self.sent = []
        self.result = {"state": "pending"}
        self.ready = True

    def readiness(self):
        return {"ready": self.ready, "reason": "Cuenta de prueba"}

    def submit(self, circuit, shots):
        if self.barrier:
            self.barrier.wait(5)
        self.sent.append((circuit, shots))
        return {"job_id": str(len(self.sent)), "backend": self.name}

    def poll(self, job_id, backend):
        assert job_id == "1" and backend == self.name
        return self.result


class FreePool(unittest.TestCase):
    def setUp(self):
        ctx = tempfile.TemporaryDirectory()
        self.addCleanup(ctx.cleanup)
        self.directory = Path(ctx.name)
        self.db = self.directory / "qpu-multiproveedor"
        pool.journal(self.db)
        self.now = 1800.0
        self.week = pool.Proposal("a" * 64, "Semanal", True, 90000.0, SPEC)
        self.offered = [self.week]

    def tick(self, name, adapter, offset=0):
        return pool.advance(
            self.db, name, adapter, lambda: self.offered, lambda: self.now, offset
        )

    def test_simultaneous_same_problem_distinct_jobs_no_orders(self):
        rendezvous = threading.Barrier(2)
        adapters = {name: Bench(name, rendezvous) for name in pool.PROVIDERS}
        with patch.object(pool, "proposals", return_value=self.offered) as source:
            r = pool.run(self.directory, adapters, clock=lambda: self.now)
        source.assert_called_once()
        self.assertEqual([x["shots"] for x in r["providers"]], [0, 0])
        for adapter in adapters.values():
            self.assertEqual(
                adapter.sent,
                [
                    (
                        {
                            "energies": SPEC["energies"],
                            "gamma": 2.0,
                            "beta": 0.2,
                            "valid_until_epoch": self.week.expires,
                        },
                        512,
                    )
                ],
            )
            adapter.result = {
                "state": "completed",
                "counts": {"00": 26, "01": 410, "10": 51, "11": 25},
            }
        with patch.object(pool, "proposals", side_effect=AssertionError):
            r = pool.run(self.directory, adapters, clock=lambda: self.now)
        self.assertTrue(
            all(x["agreement"] is True and x["shots"] == 512 for x in r["providers"])
        )
        self.assertFalse((self.directory / "paper_v2.sqlite3").exists())
        self.assertFalse((self.directory / "qpu-evidence.sqlite3").exists())
        with closing(sqlite3.connect(self.db / "evidence.sqlite3")) as db:
            saved = db.execute("SELECT quality,counts FROM work").fetchall()
        self.assertEqual(len(saved), 2)
        self.assertTrue(
            all(
                json.loads(row[0])["accepted"]
                and sum(json.loads(row[1]).values()) == 512
                for row in saved
            )
        )
        compared = pool.weekly_comparison(self.directory)
        # A mocked offer has no corresponding frozen weekly source in this test.
        self.assertEqual(compared[0]["comparaciones"], [])
        self.assertEqual(len(compared[0]["excluidos"]), 2)

    def test_no_account_no_offer_read_no_submission(self):
        adapter = Bench()
        adapter.ready = False
        with patch.object(pool, "proposals", side_effect=AssertionError):
            result = pool.run(self.directory, {"p": adapter}, clock=lambda: self.now)
        self.assertEqual(result["providers"][0]["state"], "Sin configurar")
        self.assertFalse(adapter.sent)

    def test_quandela_access_probe_cannot_create_or_count_a_hardware_job(self):
        adapter = Bench()
        info = {
            "ready": True,
            "backend": "qpu:demo",
            "state": "read_only",
            "reason": "La ficha de la plataforma está disponible.",
            "internal": "private",
        }
        with (
            patch.object(adapter, "readiness", return_value=info),
            patch.object(pool, "proposals", side_effect=AssertionError),
        ):
            result = pool.run(self.directory, {pool.QUANDELA: adapter})
        (row,) = result["providers"]
        self.assertEqual(
            (row["backend"], row["ready"], row["shots"], row["job_id"]),
            ("qpu:demo", False, 0, None),
        )
        self.assertNotIn("private", json.dumps(row))
        self.assertFalse(adapter.sent)

    def test_watch_polls_queued_jobs_while_another_provider_is_still_checking(self):
        slow = Bench("lento")
        fast = Bench("rápido")
        slow_started = threading.Event()
        fast_polled = threading.Event()
        fast.result = {"state": "completed", "counts": {"00": 512}}

        def delayed_readiness():
            slow_started.set()
            return {"ready": fast_polled.wait(3), "reason": ""}

        class Observed(Exception):
            pass

        def observe(directory, rows):
            if rows[1]["shots"] == 512:
                self.assertTrue(slow_started.is_set())
                fast_polled.set()
                raise Observed
            return {}

        with (
            patch.object(slow, "readiness", side_effect=delayed_readiness),
            patch.object(pool, "proposals", return_value=self.offered),
            patch.object(pool, "publish", side_effect=observe),
            patch.object(pool, "poll_delay", return_value=0.05),
            self.assertRaises(Observed),
        ):
            pool.run(
                self.directory,
                {"a": slow, "b": fast},
                watch=True,
                clock=lambda: self.now,
            )
        self.assertEqual(len(fast.sent), 1)
        self.assertEqual(len(slow.sent), 1)

    def test_deadline_changes_only_receipt_polling(self):
        row = {
            "job_id": "1",
            "state": pool.STATES["pending"],
            "ready": True,
            "valid_until": pool.stamp(130),
        }
        self.assertEqual(
            [pool.poll_delay(row, now) for now in (10, 106, 127, 131)], [20, 12, 5, 20]
        )
        self.assertEqual(pool.poll_delay(dict(row, ready=False), 127), 20)
        self.assertEqual(
            pool.poll_delay(dict(row, state=pool.STATES["unknown"]), 127), 60
        )
        self.assertEqual(pool.poll_delay(dict(row, job_id=None), 127), 60)

    def test_quafu_measures_in_parallel_without_changing_the_512_shot_study(self):
        barrier = threading.Barrier(3)
        adapters = {name: Bench(name, barrier) for name in pool.PROVIDERS}
        adapters[pool.QUAFU] = Bench(pool.QUAFU)

        def weekly_tick(directory, adapter, clock):
            self.assertEqual(directory, self.directory)
            self.assertIs(adapter, adapters[pool.QUAFU])
            self.assertEqual(clock(), self.now)
            barrier.wait(5)
            return {
                "provider": pool.QUAFU,
                "state": "Medición recibida",
                "ready": True,
                "shots": 1024,
                "agreement": None,
                "job_id": "prueba",
            }

        with (
            patch.object(pool, "proposals", return_value=self.offered),
            patch("market_replay.quafu_forward.tick", side_effect=weekly_tick),
        ):
            result = pool.run(self.directory, adapters, clock=lambda: self.now)
        self.assertEqual([row["shots"] for row in result["providers"]], [0, 0, 1024])
        with closing(sqlite3.connect(self.db / "evidence.sqlite3")) as db:
            self.assertEqual(
                {r[0] for r in db.execute("SELECT provider FROM work")},
                set(pool.PROVIDERS),
            )

    def test_new_provider_failure_keeps_the_other_diagnostics_available(self):
        adapters = {name: Bench(name) for name in (*pool.PROVIDERS, pool.QUAFU)}
        for adapter in adapters.values():
            adapter.ready = False
        with patch(
            "market_replay.quafu_forward.tick", side_effect=RuntimeError("private")
        ):
            result = pool.run(self.directory, adapters, clock=lambda: self.now)
        self.assertEqual(
            [row["state"] for row in result["providers"]],
            ["Sin configurar", "Sin configurar", "Error del observador"],
        )
        self.assertNotIn("private", json.dumps(result))

    def test_operator_can_close_only_an_old_uncertain_quafu_submission(self):
        from market_replay import quafu_forward

        with (
            closing(sqlite3.connect(self.directory / quafu_forward.DATABASE)) as db,
            db,
        ):
            db.execute(quafu_forward.SCHEMA)
            for key, state in (("lost", "unknown"), ("attached", "pending")):
                db.execute(
                    """INSERT INTO work(input_hash,created,expires,attempted,state,energies)
                           VALUES(?,100,90000,100,?,'[]')""",
                    (key, state),
                )
            db.commit()
            args = [
                "free_pool",
                "--data",
                str(self.directory),
                "--cerrar-envio-conciliado",
                pool.QUAFU,
            ]
            with (
                patch("sys.argv", args + ["lost"]),
                patch.object(pool.time, "time", return_value=200),
                patch("sys.stderr"),
                self.assertRaises(SystemExit),
            ):
                pool.main()
            with (
                patch("sys.argv", args + ["lost"]),
                patch.object(pool.time, "time", return_value=1001),
                patch("builtins.print"),
            ):
                pool.main()
            with (
                patch("sys.argv", args + ["attached"]),
                patch.object(pool.time, "time", return_value=1001),
                patch("sys.stderr"),
                self.assertRaises(SystemExit),
            ):
                pool.main()
            self.assertEqual(
                dict(db.execute("SELECT input_hash,state FROM work")),
                {"lost": "closed", "attached": "pending"},
            )

    def test_lost_create_reply_never_resent_but_definitive_preflight_can_retry(self):
        adapter = Bench()
        with patch.object(adapter, "submit", side_effect=TimeoutError) as send:
            self.tick("unknown", adapter)
            self.now += 400
            self.offered = [
                pool.Proposal("another", "Otro circuito", True, 90000.0, SPEC)
            ]
            self.tick("unknown", adapter)
            self.assertEqual(send.call_count, 1)

        class NoPost(ValueError):
            definitely_not_submitted = True

        with patch.object(adapter, "submit", side_effect=NoPost) as send:
            self.tick("refused", adapter)
            self.tick("refused", adapter)
            self.now += 61
            self.tick("refused", adapter)
            self.now += 61
            self.tick("refused", adapter)
            self.assertEqual(send.call_count, 2)

    def test_reconciles_job_after_timeout_even_when_quota_depleted(self):
        adapter = Bench()
        self.tick("provider", adapter)
        adapter.ready = False
        with patch.object(adapter, "poll", side_effect=TimeoutError):
            result = self.tick("provider", adapter)
        self.assertEqual(result["job_id"], "1")
        self.now = self.week.expires
        adapter.result = {"state": "completed", "counts": {"00": 512}}
        done = self.tick("provider", adapter)
        self.assertEqual(
            (done["state"], done["agreement"]), (pool.STATES["late"], False)
        )
        self.assertEqual(len(adapter.sent), 1)

    def test_corrupt_count_totals_never_publish_physical_readouts(self):
        adapter = Bench()
        self.tick("p", adapter)
        adapter.result = {"state": "completed", "counts": {"01": 511}}
        status = self.tick("p", adapter)
        self.assertEqual(
            (status["state"], status["shots"], status["agreement"]),
            (pool.STATES["invalid"], 0, None),
        )

    def test_tied_modes_do_not_imply_classical_agreement(self):
        adapter = Bench()
        self.tick("p", adapter)
        adapter.result = {
            "state": "completed",
            "counts": {"00": 128, "01": 128, "10": 128, "11": 128},
        }
        status = self.tick("p", adapter)
        self.assertEqual(status["shots"], 512)
        self.assertIsNone(status["agreement"])

    def test_freshness_provider_rotation_and_daily_allowance(self):
        adapters = [Bench("a"), Bench("b")]
        self.offered = [
            pool.Proposal(str(i), s, False, self.now + 100, SPEC)
            for i, s in enumerate(("BTC", "gate:ASSET", "kraken:ASSET"))
        ]
        self.offered.insert(0, pool.Proposal("expired", "MEXC:X", True, self.now, SPEC))
        for index, adapter in enumerate(adapters):
            result = self.tick(adapter.name, adapter, index)
            self.assertEqual(result["instrument"], self.offered[index + 2].instrument)
            adapter.result = {"state": "failed"}
            self.tick(adapter.name, adapter, index)
            self.tick(adapter.name, adapter, index)
            self.assertEqual(len(adapter.sent), 1)

    def test_external_intraday_receipt_can_arrive_in_time_with_changed_input(self):
        intraday = pool.Proposal("f" * 64, "gate:ACN1", False, self.now + 30, SPEC)
        adapter = Bench()

        def step(matching):
            return pool.advance(
                self.db,
                "iqm",
                adapter,
                lambda: [intraday],
                lambda: self.now,
                0,
                current_input=lambda key, at: matching,
            )

        self.assertEqual(step(False)["state"], pool.STATES["refused"])
        self.assertFalse(adapter.sent)
        intraday = pool.Proposal("e" * 64, "gate:ACN1", False, self.now + 30, SPEC)
        self.assertEqual(step(True)["state"], pool.STATES["pending"])
        self.now += 20
        adapter.result = {"state": "completed", "counts": {"00": 512}}
        reported = step(False)
        self.assertEqual(
            (reported["state"], reported["shots"], reported["input_match_at_receipt"]),
            (pool.STATES["received"], 512, False),
        )
        self.assertIn("misma huella", reported["reason"])
        self.assertEqual(len(adapter.sent), 1)

    def test_only_causal_weekly_original_and_dated_screened_catalogue(self):
        with (
            closing(sqlite3.connect(self.directory / "qpu-evidence.sqlite3")) as db,
            db,
        ):
            db.execute(strategic.SCHEMA)
            params = {
                strategic.SYMBOL: dict(
                    SPEC, energies=list(range(8)), probabilities=[1] + [0] * 7
                )
            }
            values = (
                strategic.fingerprint({"week_end": 0}, params),
                0,
                0.0,
                1799.0,
                strategic.WEEK,
                strategic.canonical({"week_end": 0}),
                strategic.canonical(params),
            )
            db.execute("INSERT INTO strategic_proposals VALUES(?,?,?,?,?,?,?)", values)
        with (
            closing(
                sqlite3.connect(self.directory / "universe-strategy.sqlite3")
            ) as db,
            db,
        ):
            db.execute("CREATE TABLE entry_probes(market,proposed,signal,due)")
            db.execute("CREATE TABLE bars(market,close_at,close_price,known)")
            db.executemany(
                "INSERT INTO entry_probes VALUES(?,?,?,?)",
                [
                    ("kraken:AAA", 1790.0, "good", 2690.0),
                    ("gate:future", 1801.0, "future", 2701.0),
                ],
            )
            db.executemany(
                "INSERT INTO bars VALUES(?,?,?,?)",
                [
                    ("kraken:AAA", t, 1 + t / 6000, t + 1)
                    for t in (600, 900, 1200, 1500, 1800)
                ],
            )
        self.assertEqual(
            [x.instrument for x in pool.proposals(self.directory, self.now)],
            ["Cartera semanal", "kraken:AAA"],
        )
        self.assertNotIn(
            "kraken:AAA", [p.instrument for p in pool.proposals(self.directory, 1802)]
        )
        with (
            closing(sqlite3.connect(self.directory / "qpu-evidence.sqlite3")) as db,
            db,
        ):
            db.execute("UPDATE strategic_proposals SET inputs='{}'")
        self.assertEqual(pool.proposals(self.directory, 1900.0), [])

    def test_duplicate_watcher_does_not_take_another_claim(self):
        with pool.exclusive(self.db):
            with self.assertRaises(RuntimeError) as raised:
                pool.run(self.directory, {"one": Bench()})
            self.assertIn(
                raised.exception.__cause__.errno, (errno.EACCES, errno.EAGAIN)
            )

    @unittest.skipUnless(os.name == "nt", "Configuración del HP")
    def test_quafu_setup_binds_opt_in_to_the_current_token(self):
        from engines.quantum import setup_free as config

        with (
            patch("sys.argv", ["setup_free", "quafu"]),
            patch("builtins.print"),
            patch("builtins.input", return_value="no") as confirm,
            patch.object(config, "getpass", return_value="synthetic") as get_token,
            patch.object(config, "write_account") as save,
        ):
            config.main()
            get_token.assert_not_called()
            save.assert_not_called()
            confirm.return_value = "sí"
            config.main()
        save.assert_called_once_with(
            "quafu",
            {
                "QUNBIT_QUAFU_TOKEN": "synthetic",
                "QUNBIT_QUAFU_FREE_TOKEN_SHA256": hashlib.sha256(
                    b"synthetic"
                ).hexdigest(),
            },
        )

    @unittest.skipUnless(os.name == "nt", "DPAPI CurrentUser de Windows")
    def test_private_configuration_reloads_and_removes_without_exposing_credentials(
        self,
    ):
        from engines.quantum import setup_free as config

        values = dict(
            zip(
                config.NAMES["iqm"],
                ("a-synthetic-token", "test-hash", "garnet"),
                strict=True,
            )
        )
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.directory)}):
            for name in values:
                os.environ.pop(name, None)
            account = config.LocalAccount(
                "iqm", lambda: os.environ.get("QUNBIT_IQM_TOKEN")
            )
            self.assertIsNone(account.get())
            config.write_account("iqm", values)
            self.assertNotIn(
                b"a-synthetic-token", config.account_path("iqm").read_bytes()
            )
            self.assertEqual(account.get(), "a-synthetic-token")
            config.account_path("iqm").unlink()
            self.assertIsNone(account.get())
