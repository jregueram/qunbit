import hashlib
import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from engines.quantum import quafu_sqc as sqc
from engines.quantum import strategic
from engines.quantum.tournament import probabilities
from market_replay import quafu_forward as forward

TOKEN = "fixture-only"
PERMIT = {
    "QUNBIT_QUAFU_TOKEN": TOKEN,
    "QUNBIT_QUAFU_FREE_TOKEN_SHA256": hashlib.sha256(TOKEN.encode()).hexdigest(),
}
ENERGIES = [0.1, -0.5, 0.3, 0.7, 0.11, 0.3, -0.2, 0.6]
SPEC = {
    "energies": ENERGIES,
    "gamma": 0.7,
    "beta": 0.3,
    "probabilities": probabilities(ENERGIES, 3, 0.7, 0.3),
}
QASM = "OPENQASM 2.0; qreg q[24]; creg ro[3];" + "".join(
    f"measure q[{q}] -> ro[{c}];" for q, c in ((14, 0), (12, 1), (18, 2))
)
COUNTS = {"001": 123, "110": 901}


class API:
    def __init__(self):
        self.calls = []
        self.queues = {
            "Simulation": 0,
            "Dongling": "Offline",
            "Baihua": 0,
            "Miaofeng": True,
        }
        self.result = {
            "tid": 42,
            "status": "Finished",
            "count": COUNTS,
            "chip": "Baihua",
            "transpiled": QASM,
            "corrected": {"111": 1},
        }
        self.ack = 42

    def __call__(self, method, path, token, **kwargs):
        self.calls.append((method, path, kwargs))
        if token != TOKEN:
            raise AssertionError("Unexpected token")
        if path == "/task/status/0":
            return self.queues
        if path == "/task/run/":
            return self.ack
        if path == "/task/result/42":
            return self.result
        raise AssertionError(path)


class QuafuAccess(unittest.TestCase):
    def test_receipt_must_measure_wires_declared_by_the_device(self):
        self.assertTrue(sqc.three_readouts(QASM.replace("q[14]", "q [ 14 ]")))
        for malformed in (
            QASM.replace("q[14]", "q[99]"),
            QASM.replace("q[12]", "missing[12]"),
            QASM.replace("qreg q[24];", "qreg q[24]; qreg q[42];"),
            QASM.replace("q[14]", "q[012]"),
        ):
            with self.subTest(malformed=malformed):
                self.assertFalse(sqc.three_readouts(malformed))

    def setUp(self):
        self.enterContext(patch.dict(os.environ, PERMIT))
        self.api = API()
        self.provider = sqc.QuafuSQC(self.api, clock=lambda: 100)

    def test_consent_is_bound_to_this_token_and_real_named_chips(self):
        with patch.dict(os.environ, {"QUNBIT_QUAFU_TOKEN": "rotated"}):
            self.assertFalse(self.provider.readiness()["ready"])
            self.assertEqual(self.api.calls, [])
        self.assertEqual(self.provider.readiness()["backend"], "Baihua")
        self.api.queues = {
            "Simulator": 0,
            "Baihua": True,
            "Haituo": "Maintenance",
            "Other": 0,
        }
        self.assertFalse(self.provider.readiness()["ready"])

    def test_transport_uses_verified_fixed_https_without_redirect_or_ambient_identity(
        self,
    ):
        session = Mock()
        session.request.return_value.status_code = 302
        with patch("requests.Session") as factory:
            factory.return_value.__enter__.return_value = session
            with self.assertRaises(RuntimeError):
                sqc._transport("GET", "/task/status/0", TOKEN)
        self.assertIs(session.trust_env, False)
        session.request.assert_called_once_with(
            "GET",
            "https://quafu-sqc.baqis.ac.cn/task/status/0",
            headers={"token": TOKEN},
            verify=True,
            timeout=(5, 15),
            allow_redirects=False,
        )

    @unittest.skipUnless(find_spec("qiskit"), "Requiere Qiskit")
    def test_semantics_and_payload_with_no_input_metadata(self):
        signal = {
            **SPEC,
            "valid_until_epoch": 101,
            "extra_private_note": "private-marker",
        }
        receipt = self.provider.submit(signal)
        method, path, request = self.api.calls[-1]
        self.assertEqual(
            (method, path, receipt["backend"], receipt["job_id"]),
            ("POST", "/task/run/", "Baihua", "42"),
        )
        self.assertEqual(request["params"]["shots"], 1024)
        self.assertEqual(
            request["json"]["options"], {"compiler": "qiskit", "correct": False}
        )
        qasm = request["json"]["circuit"]
        self.assertTrue(sqc.three_readouts(qasm))
        self.assertEqual(
            receipt["circuit_sha256"], hashlib.sha256(qasm.encode()).hexdigest()
        )
        self.assertNotIn("private-marker", json.dumps(request))
        self.assertNotIn("clientip", json.dumps(request))
        count = len(self.api.calls)
        with self.assertRaises(sqc.Unavailable):
            self.provider.submit(
                {**signal, "probabilities": list(reversed(SPEC["probabilities"]))}
            )
        self.assertEqual(len(self.api.calls), count)

    def test_no_submission_on_wrong_shots_or_stale_or_changed_permission(self):
        for shots, deadline in ((512, 101), (1024, 100), (1024, float("inf"))):
            with self.assertRaises(sqc.Unavailable):
                self.provider.submit({**SPEC, "valid_until_epoch": deadline}, shots)
        self.assertEqual(self.api.calls, [])

        def revoke(_):
            os.environ["QUNBIT_QUAFU_FREE_TOKEN_SHA256"] = ""
            return QASM.encode(), None

        with (
            patch.object(sqc, "weekly_qasm", side_effect=revoke),
            self.assertRaises(sqc.Unavailable),
        ):
            self.provider.submit({**SPEC, "valid_until_epoch": 101})
        self.assertEqual(self.api.calls, [])

    def test_expiry_during_preparation_and_non_integer_ack(self):
        with patch.object(sqc, "weekly_qasm", return_value=(QASM.encode(), None)):
            self.provider.clock = Mock(side_effect=(99, 101))
            with self.assertRaises(sqc.Unavailable):
                self.provider.submit({**SPEC, "valid_until_epoch": 100})
            self.assertFalse(any(c[0] == "POST" for c in self.api.calls))
            self.provider.clock = lambda: 99
            self.api.ack = "42"
            with self.assertRaises(sqc.Unconfirmed):
                self.provider.submit({**SPEC, "valid_until_epoch": 100})
            self.assertEqual(sum(c[0] == "POST" for c in self.api.calls), 1)

    def test_returns_native_histogram_and_rejects_mismatched_evidence(self):
        good = self.api.result.copy()
        self.assertEqual(self.provider.poll("42", "Baihua")["counts"], COUNTS)
        for modified in (
            {"tid": 43},
            {"chip": "Simulator"},
            {"count": {"001": 512}},
            {"count": {"11": 1024}},
            {"count": {"001": 1023, "111": True}},
            {"transpiled": QASM.replace("ro[1]", "ro[0]")},
            {"status": "Failed"},
        ):
            self.api.result = {**good, **modified}
            self.assertNotEqual(
                self.provider.poll("42", "Baihua")["state"], "completed"
            )
        self.api.result = {}
        self.assertEqual(self.provider.poll("42", "Baihua")["state"], "pending")
        self.api.result = {k: v for k, v in good.items() if k != "chip"}
        self.assertEqual(self.provider.poll("42", "Baihua")["state"], "invalid")
        self.api.result = {**good, "circuit": QASM}
        self.assertEqual(
            self.provider.poll("42", "Baihua")["circuit_echo_sha256"],
            hashlib.sha256(QASM.encode()).hexdigest(),
        )
        with self.assertRaises(ValueError):
            self.provider.poll("../x", "Baihua")


class WeeklyJournal(unittest.TestCase):
    def setUp(self):
        self.area = self.enterContext(TemporaryDirectory())
        self.directory = Path(self.area)
        self.now = 12
        self.provider = Mock()
        self.provider.readiness.return_value = {"ready": True}
        self.provider.submit.return_value = {
            "job_id": "42",
            "backend": "Baihua",
            "circuit_sha256": "a" * 64,
        }
        self.provider.poll.return_value = {
            "state": "completed",
            "counts": COUNTS,
            "transpiled": QASM,
            "chip_echoed": True,
        }

    def seed(self, week=0, recorded=11):
        inputs = {"week_end": week, "source": "private"}
        specs = {strategic.SYMBOL: SPEC}
        key = strategic.fingerprint(inputs, specs)
        with (
            closing(sqlite3.connect(self.directory / "qpu-evidence.sqlite3")) as db,
            db,
        ):
            db.execute(strategic.SCHEMA)
            db.execute(
                "INSERT INTO strategic_proposals VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    week,
                    week + 10,
                    week + recorded,
                    week + strategic.WEEK,
                    json.dumps(inputs),
                    json.dumps(specs),
                ),
            )
        return key

    def tick(self):
        return forward.tick(self.directory, self.provider, lambda: self.now)

    def test_one_weekly_post_under_concurrency_and_late_receipt_after_restart(self):
        self.seed()
        self.provider.poll.return_value = {"state": "pending", "counts": {}}
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.tick(), range(4)))
        self.assertEqual(self.provider.submit.call_count, 1)
        self.assertEqual(self.provider.submit.call_args.args[1], 1024)
        self.provider.poll.return_value = {
            "state": "completed",
            "counts": COUNTS,
            "transpiled": QASM,
            "chip_echoed": True,
        }
        self.now = strategic.WEEK
        status = self.tick()
        self.assertEqual(
            (status["state"], status["shots"], status["agreement"]),
            ("Medición tardía", 1024, False),
        )
        self.assertEqual(self.tick()["job_id"], "42")
        self.assertEqual(self.provider.submit.call_count, 1)
        with closing(sqlite3.connect(self.directory / forward.DATABASE)) as db:
            parsed, parsed_qasm = db.execute(
                "SELECT counts,transpiled FROM work"
            ).fetchone()
            self.assertEqual((json.loads(parsed), parsed_qasm), (COUNTS, QASM))

    def test_partial_permutation_agreement_remains_undetermined_without_new_price_data(
        self,
    ):
        self.seed()
        self.tick()
        self.provider.poll.return_value["counts"] = {"001": 1024}
        (self.directory / "qpu-evidence.sqlite3").unlink()
        status = self.tick()
        self.assertEqual(
            (status["state"], status["shots"], status["agreement"]),
            ("Medición recibida", 1024, None),
        )

    def test_unknown_post_blocks_even_a_new_week_and_stale_or_future_rows_never_send(
        self,
    ):
        self.seed(recorded=13)
        self.tick()
        self.provider.submit.assert_not_called()
        self.now = strategic.WEEK
        self.tick()
        self.provider.submit.assert_not_called()
        self.now = 13
        self.provider.submit.side_effect = TimeoutError()
        self.assertIn("conciliación", self.tick()["state"])
        self.now = strategic.WEEK + 12
        self.seed(week=strategic.WEEK)
        self.assertIn("conciliación", self.tick()["state"])
        self.provider.submit.assert_called_once()

    def test_proven_unsent_preparation_can_retry_only_after_24_hours(self):
        self.seed()
        self.provider.submit.side_effect = sqc.Unavailable("temporal")
        self.tick()
        self.now += forward.DAY - 1
        self.tick()
        self.provider.submit.assert_called_once()
        self.now += 1
        self.provider.submit.side_effect = None
        self.assertEqual(self.tick()["state"], "En cola de hardware")
        self.assertEqual(self.provider.submit.call_count, 2)

    def test_clock_rollback_after_source_snapshot_cannot_backdate_a_submission(self):
        self.seed()
        forward.tick(self.directory, self.provider, Mock(side_effect=(12, 9)))
        self.provider.submit.assert_not_called()
        with closing(sqlite3.connect(self.directory / forward.DATABASE)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM work").fetchone()[0], 0)

    def test_corrupt_completed_counts_are_never_published(self):
        self.seed()
        self.tick()
        self.provider.poll.return_value["counts"] = {"000": 512}
        status = self.tick()
        self.assertEqual(
            (status["state"], status["shots"], status["agreement"]),
            ("Recibo inválido", 0, None),
        )

    def test_receipt_for_another_circuit_on_the_same_chip_cannot_be_attributed(self):
        self.seed()
        self.tick()
        self.provider.poll.return_value["circuit_echo_sha256"] = "b" * 64
        self.assertEqual(self.tick()["state"], "Recibo inválido")
