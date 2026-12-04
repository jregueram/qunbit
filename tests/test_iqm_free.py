import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from engines.quantum import iqm_free as iqm

JOB = str(uuid4())
SPEC = {"energies": [0.1, -0.3, 0.6, 0.2], "beta": 0.28, "gamma": 0.7}
TOKEN = "fixture-account-scoped-token"
ENV = {
    "QUNBIT_IQM_TOKEN": TOKEN,
    "QUNBIT_IQM_STARTER_TOKEN_SHA256": hashlib.sha256(TOKEN.encode()).hexdigest(),
}


def fixture_environment(values):
    profile = {
        k: os.environ[k]
        for k in ("USERPROFILE", "LOCALAPPDATA", "HOME", "SYSTEMROOT", "TEMP", "TMP")
        if k in os.environ
    }
    return patch.dict(os.environ, profile | values, clear=True)


def receipt(counts=None):
    result = Mock(
        success=True,
        job_id=JOB,
        backend_name="garnet",
        results=[Mock(success=True, shots=512)],
    )
    result.data.return_value = {
        "metadata": {"qunbit_starter": 1, "qpu": "garnet", "width": 3, "shots": 512}
    }
    result.get_counts.return_value = (
        counts if counts is not None else {"001": 400, "100": 112}
    )
    return result


class IQMTest(unittest.TestCase):
    def test_probe_verifies_installed_driver_without_loading_compiler(self):
        with (
            patch("importlib.metadata.version", return_value=iqm.SDK_VERSION),
            patch("importlib.util.find_spec", return_value=object()) as driver,
        ):
            self.assertEqual(iqm._run({"operation": "probe"}), {"sdk": iqm.SDK_VERSION})
            driver.assert_called_once_with("iqm.qiskit_iqm")
            driver.return_value = None
            with self.assertRaises(iqm.IQMUnavailable):
                iqm._run({"operation": "probe"})

    def test_requires_matching_attestation_before_network_or_sdk(self):
        for env in (
            {},
            {"IQM_TOKEN": TOKEN},
            ENV | {"QUNBIT_IQM_STARTER_TOKEN_SHA256": "0" * 64},
            ENV | {"QUNBIT_IQM_BACKEND": "garnet:mock"},
        ):
            with (
                self.subTest(env=tuple(env)),
                fixture_environment(env),
                patch.object(iqm, "_ready") as net,
                patch.object(iqm, "_worker_call") as worker,
            ):
                self.assertFalse(iqm.IQMFree().readiness()["ready"])
                with self.assertRaises(iqm.IQMUnavailable):
                    iqm.IQMFree().submit(SPEC, 512)
                net.assert_not_called()
                worker.assert_not_called()

    def test_public_readiness_redacts_exceptions_and_requires_physical_alias_and_id(
        self,
    ):
        import requests

        response = Mock(status_code=200)
        with (
            fixture_environment(ENV),
            patch.object(iqm, "_interpreter", return_value=Path(sys.executable)),
            patch.object(iqm, "_worker_call"),
            patch("requests.get", return_value=response) as get,
        ):
            provider = iqm.IQMFree()
            for items, expected in (
                ([], False),
                ([{"alias": "garnet:mock", "id": JOB}], False),
                ([{"alias": "garnet", "id": "bad"}], False),
                ([{"alias": "garnet", "id": JOB}], True),
            ):
                response.json.return_value = {"quantum_computers": items}
                self.assertEqual(provider.readiness()["ready"], expected)
            self.assertEqual(
                get.call_args.args[0], iqm.HOST + "/api/v1/quantum-computers"
            )
            self.assertIs(get.call_args.kwargs["allow_redirects"], False)
            get.side_effect = requests.Timeout(TOKEN)
            self.assertNotIn(TOKEN, provider.readiness()["reason"])

    def test_rejects_bad_circuits_missing_or_oversized_shots_before_io(self):
        invalid = [
            ({}, 512),
            (SPEC | {"beta": float("nan")}, 512),
            (SPEC | {"gamma": True}, 512),
            (SPEC | {"energies": [1, 2]}, 512),
            (SPEC, 513),
            (SPEC, False),
            (SPEC, -3),
        ]
        provider = iqm.IQMFree()
        with patch.object(provider, "_target") as target:
            for spec, shots in invalid:
                with (
                    self.subTest(spec=spec, shots=shots),
                    self.assertRaises(iqm.IQMUnavailable) as ctx,
                ):
                    provider.submit(spec, shots)
                self.assertTrue(ctx.exception.definitely_not_submitted)
            target.assert_not_called()

    def test_submit_selects_one_circuit_and_removes_unrelated_fields(self):
        provider = iqm.IQMFree()
        handle = {"job_id": JOB, "backend": "garnet"}
        with (
            patch.object(provider, "_target", return_value="garnet"),
            patch.object(iqm, "_worker_call", return_value=handle) as worker,
        ):
            self.assertEqual(
                provider.submit(SPEC | {"instrument": "private-symbol"}, 512), handle
            )
            worker.assert_called_once_with(
                {"operation": "submit", "backend": "garnet", "spec": SPEC, "shots": 512}
            )

    def test_poll_validates_identifiers_and_matches_original_device_after_restart(self):
        with (
            fixture_environment(ENV | {"QUNBIT_IQM_BACKEND": "emerald"}),
            patch.object(iqm, "_worker_call") as worker,
        ):
            for name, jid in (("simulator", JOB), ("garnet", "../jobs/")):
                with self.assertRaises((ValueError, iqm.IQMUnavailable)):
                    iqm.IQMFree().poll(jid, name)
            worker.assert_not_called()
            iqm.IQMFree().poll(JOB, "garnet")
            worker.assert_called_once_with(
                {"operation": "poll", "backend": "garnet", "job_id": JOB}
            )

    def test_readout_rejects_wrong_job_device_tags_width_or_shot_count(self):
        self.assertEqual(
            iqm._readout(receipt(), JOB, "garnet"),
            {"state": "completed", "counts": {"001": 400, "100": 112}},
        )
        bad = [
            receipt({"00": 512}),
            receipt({"00x": 512}),
            receipt({"001": 1}),
            receipt({"001": 511, "011": True}),
            receipt({"001": 513, "010": -1}),
        ]
        mismatch = receipt()
        mismatch.data.return_value["metadata"]["qpu"] = "emerald"
        bad.append(mismatch)
        for wrong in bad:
            self.assertEqual(iqm._readout(wrong, JOB, "garnet")["state"], "failed")
        self.assertEqual(
            iqm._readout(receipt(), str(uuid4()), "garnet")["state"], "failed"
        )

    def test_worker_secret_never_in_argv_payload_or_errors_ambiguous_timeout(self):
        with (
            fixture_environment(
                ENV | {"IBM_API_KEY": "unrelated", "IQM_TOKEN": "other"}
            ),
            patch.object(iqm, "_interpreter", return_value=Path(sys.executable)),
            patch.object(subprocess, "run") as run,
        ):
            req = {
                "operation": "submit",
                "backend": "garnet",
                "spec": SPEC,
                "shots": 512,
            }
            run.return_value = Mock(returncode=1, stdout="oops " + TOKEN, stderr=TOKEN)
            with self.assertRaises(RuntimeError) as ctx:
                iqm._worker_call(req)
            self.assertFalse(getattr(ctx.exception, "definitely_not_submitted", False))
            self.assertNotIn(TOKEN, str(ctx.exception))
            self.assertNotIn(TOKEN, json.dumps(run.call_args.args))
            self.assertNotIn(TOKEN, run.call_args.kwargs["input"])
            self.assertNotIn("IQM_TOKEN", run.call_args.kwargs["env"])
            self.assertNotIn("IBM_API_KEY", run.call_args.kwargs["env"])
            run.return_value = Mock(returncode=1, stdout='{"preflight": true}')
            with self.assertRaises(iqm.IQMUnavailable):
                iqm._worker_call(req)
            run.side_effect = subprocess.TimeoutExpired("IQM", 90)
            with self.assertRaises(RuntimeError) as ctx:
                iqm._worker_call(req)
            self.assertFalse(getattr(ctx.exception, "definitely_not_submitted", False))


@unittest.skipUnless(
    importlib.util.find_spec("iqm"), "requiere el entorno dedicado de IQM"
)
class SDKContractTest(unittest.TestCase):
    def test_deadline_is_preserved_and_expires_during_compilation(self):
        provider = iqm.IQMFree()
        deadline = 100.0
        with (
            patch.object(iqm.time, "time", return_value=99),
            patch.object(provider, "_target", return_value="garnet"),
            patch.object(iqm, "_worker_call") as child,
        ):
            provider.submit(SPEC | {"valid_until_epoch": deadline}, 512)
            for value in (float("nan"), True, "100", 99):
                with self.assertRaises(iqm.IQMUnavailable):
                    provider.submit(SPEC | {"valid_until_epoch": value}, 512)
        request = child.call_args.args[0]
        self.assertEqual(request["spec"]["valid_until_epoch"], deadline)
        with (
            fixture_environment(ENV),
            patch("iqm.qiskit_iqm.IQMProvider") as factory,
            patch.object(iqm, "_compile") as compile_circuit,
            patch.object(iqm.time, "time", return_value=deadline),
        ):
            backend = factory.return_value.get_backend.return_value
            backend.name = "garnet"
            with self.assertRaises(iqm.IQMUnavailable) as ctx:
                iqm._run(request)
            self.assertTrue(ctx.exception.definitely_not_submitted)
            compile_circuit.assert_called_once()
            backend.run.assert_not_called()

    def test_transpile_real_qaoa_and_decode_asymmetric_physical_key_order(self):
        from iqm.qiskit_iqm import IQMFakeGarnet, IQMJob
        from iqm.station_control.interface.models import CircuitMeasurementCounts
        from qiskit.result import Result

        for width in (2, 3):
            spec = SPEC | {"energies": [(i + 1) / 7 for i in range(2**width)]}
            # The topology is local and no run or authentication method is invoked.
            circuit = iqm._compile(spec, 512, IQMFakeGarnet())
            self.assertEqual(circuit.count_ops()["measure"], width)
            self.assertEqual(
                set(circuit.count_ops()) - {"r", "cz", "measure", "barrier", "id"},
                set(),
            )
        raw = CircuitMeasurementCounts(
            measurement_keys=[f"meas_3_0_{b}" for b in (0, 1, 2)],
            counts={"100": 400, "001": 112},
        )
        converted = IQMJob._iqm_format_measurement_counts(raw, 512)
        tag = {"qunbit_starter": 1, "qpu": "garnet", "width": 3, "shots": 512}
        result = Result.from_dict(
            {
                "success": True,
                "backend_name": "garnet",
                "backend_version": "",
                "qobj_id": "",
                "job_id": JOB,
                "results": [
                    {
                        "shots": 512,
                        "success": True,
                        "header": {"name": "fixture"},
                        "data": {"counts": converted, "metadata": tag},
                    }
                ],
            }
        )
        self.assertEqual(
            iqm._readout(result, JOB, "garnet")["counts"], {"001": 400, "100": 112}
        )

    def test_sdk_job_submission_and_recovery_without_physical_requests(self):
        with (
            fixture_environment(ENV),
            patch("iqm.qiskit_iqm.IQMProvider") as factory,
            patch.object(iqm, "_compile") as compile_circuit,
        ):
            backend = factory.return_value.get_backend.return_value
            backend.name = "garnet"
            backend.run.return_value.job_id.return_value = JOB
            req = {
                "operation": "submit",
                "backend": "garnet",
                "spec": SPEC,
                "shots": 512,
            }
            self.assertEqual(iqm._run(req), {"job_id": JOB, "backend": "garnet"})
            factory.assert_called_with(iqm.HOST, quantum_computer="garnet", token=TOKEN)
            backend.run.assert_called_once_with(
                compile_circuit.return_value,
                shots=512,
                memory=False,
                use_timeslot=False,
            )
            job = backend.retrieve_job.return_value
            for state, outcome in (
                ("QUEUED", "pending"),
                ("RUNNING", "pending"),
                ("ERROR", "failed"),
                ("CANCELLED", "failed"),
            ):
                job.status.return_value.name = state
                self.assertEqual(
                    iqm._run({"operation": "poll", "backend": "garnet", "job_id": JOB})[
                        "state"
                    ],
                    outcome,
                )
            job.result.assert_not_called()
            job.status.return_value.name = "DONE"
            job.result.return_value = receipt()
            self.assertEqual(
                iqm._run({"operation": "poll", "backend": "garnet", "job_id": JOB})[
                    "state"
                ],
                "completed",
            )
            backend.retrieve_job.assert_called_with(JOB, memory=False)
            compile_circuit.side_effect = ValueError()
            with self.assertRaises(iqm.IQMUnavailable):
                iqm._run(req)
            compile_circuit.side_effect = None
            backend.run.side_effect = ConnectionError("lost reply")
            with self.assertRaises(ConnectionError) as ctx:
                iqm._run(req)
            self.assertFalse(getattr(ctx.exception, "definitely_not_submitted", False))


if __name__ == "__main__":
    unittest.main()
