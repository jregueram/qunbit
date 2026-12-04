import copy
import importlib.util
import os
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from engines.quantum import open_quantum as oq


ORG, DEVICE, UPLOAD, PREP, JOB = [str(UUID(int=n)) for n in range(1, 6)]
ENV = {"OPENQUANTUM_ORGANIZATION_ID": ORG, "QUNBIT_OPENQUANTUM_SPARK_ONLY_ORG": ORG,
       "QUNBIT_OPENQUANTUM_PUBLIC_CIRCUITS_ORG": ORG}
SPEC = {"energies": [1, 0, 3, 5, 2, 4, 8, 6], "gamma": .23, "beta": .4}


def fixture_environment():
    # Keep Windows' profile and cache paths for the SDK and its plugin loader.
    return patch.dict(os.environ, {**ENV, "QUNBIT_OPENQUANTUM_BACKEND": ""})


class API:
    """Local responses shaped as the Scheduler and Management HTTP contracts."""

    def __init__(self):
        self.balances = [{"spark_credits": 2, "full_credits": 0, "limited_credits": 0}]
        self.device = {"id": DEVICE, "short_code": "vendor:qpu", "type": "QPU", "status": "Online",
                       "accepting_jobs": True, "spark_available": True, "queue_depth": 1}
        self.quote = {"status": "Completed", "quote": [{"execution_plan_id": oq.PUBLIC, "price": 2,
                      "queue_priorities": [{"queue_priority_id": oq.STANDARD, "price_increase": 0}]}]}
        self.counts = {"001": 2, "110": 1}
        self.job_status = "Completed"
        self.prepared = {"organization_id": ORG, "backend_class_id": DEVICE, "shots": 3,
                         "name": "qunbit-qaoa-3q-0123456789abcdef"}
        self.calls = []
        self.creates = []
        self.create_error = None

    def json(self, method, base, path, **kwargs):
        self.calls.append((method, base, path))
        if path == "/v1/users/organizations":
            return {"organizations": [{"id": ORG}], "pagination": {}}
        if path == f"/v1/organizations/{ORG}/transactions/balance":
            return self.balances.pop(0) if len(self.balances) > 1 else self.balances[0]
        if path == "/v1/backends/classes":
            return {"backend_classes": [self.device], "pagination": {}}
        if path == f"/v1/backends/classes/{DEVICE}":
            return self.device
        if path == "/v1/jobs/upload":
            return {"id": UPLOAD, "url": "https://example.invalid/in"}
        if path == "/v1/jobs/prepare":
            self.prepared = kwargs["json"]
            return {"id": PREP}
        if path == f"/v1/jobs/prepare/{PREP}":
            return {**self.prepared, **self.quote}
        if path == "/v1/jobs":
            self.creates.append(kwargs["json"])
            if self.create_error:
                raise self.create_error
            return {"id": JOB}
        if path == f"/v1/jobs/{JOB}":
            return {"id": JOB, "status": self.job_status, "job_preparation_id": PREP,
                    "execution_plan_id": oq.PUBLIC, "queue_priority_id": oq.STANDARD,
                    "output_data_url": "https://example.invalid/out"}
        raise AssertionError(path)

    def file(self, url, content=None):
        return self.counts if content is None else None


class MultiClassAPI(API):
    """Three eligible classes and one price per target, with distinct preparations."""

    def __init__(self):
        super().__init__()
        self.devices = [self.device] + [
            {**self.device, "id": str(UUID(int=n)), "short_code": f"vendor:qpu-{n}", "queue_depth": n}
            for n in (10, 11)
        ]
        self.prices = {d["id"]: p for d, p in zip(self.devices, (3, 1, 0), strict=True)}
        self.details = {d["id"]: d for d in self.devices}
        self.preparations = {}

    def json(self, method, base, path, **kwargs):
        if path == "/v1/backends/classes":
            # Include a duplicate catalog record ahead of the second distinct device.
            return {"backend_classes": [*reversed(self.devices), self.device], "pagination": {}}
        for device in self.devices:
            if path == f"/v1/backends/classes/{device['id']}":
                return self.details[device["id"]]
        if path == "/v1/jobs/prepare":
            key = str(UUID(int=20 + len(self.preparations)))
            self.preparations[key] = kwargs["json"]
            return {"id": key}
        if path.startswith("/v1/jobs/prepare/"):
            key = path.split("/")[-1]
            req = self.preparations[key]
            quote = copy.deepcopy(self.quote)
            quote["quote"][0]["price"] = self.prices[req["backend_class_id"]]
            return {**req, **quote}
        return super().json(method, base, path, **kwargs)


class OpenQuantumTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(fixture_environment())
        self.api = API()
        self.provider = oq.OpenQuantum()
        self.provider._api = self.api
        self.enterContext(patch.object(oq, "_compile", return_value=b"offline test circuit"))

    def test_current_spark_and_full_balance_schema(self):
        self.api.balances = [{"spark_credits": 25, "full_credits": 0}]
        self.assertEqual(self.provider._balance(ORG), 25)
        self.api.balances = [{"spark_credits": 25}]
        with self.assertRaises(oq.OpenQuantumUnavailable):
            self.provider._balance(ORG)

    def test_automatic_routing_prefers_a_chip_distinct_from_direct_iqm(self):
        api = self.provider._api = MultiClassAPI()
        api.devices[0].update(short_code="iqm:garnet", queue_depth=0)
        api.devices[1]["queue_depth"] = 1
        with patch.dict(os.environ, {"QUNBIT_IQM_TOKEN": "fixture"}):
            self.assertEqual(self.provider._targets(None)[0]["id"], api.devices[1]["id"])
            self.assertEqual(self.provider._targets("iqm:garnet")[0]["id"], api.devices[0]["id"])

    def test_submit_public_standard_and_one_org(self):
        result = self.provider.submit(SPEC, 3)
        self.assertEqual(result, {"backend": DEVICE, "job_id": JOB})
        self.assertEqual(self.api.creates, [{"organization_id": ORG, "job_preparation_id": PREP,
                                              "execution_plan_id": oq.PUBLIC, "queue_priority_id": oq.STANDARD}])
        self.assertEqual(self.api.calls[-2], ("GET", oq.MANAGEMENT,
                         f"/v1/organizations/{ORG}/transactions/balance"))
        self.assertEqual(self.api.calls[-1], ("POST", oq.SCHEDULER, "/v1/jobs"))
        self.assertEqual(self.api.prepared["organization_id"], ORG)

    def test_expensive_first_class_can_use_one_affordable_alternative(self):
        api = self.provider._api = MultiClassAPI()
        second = api.devices[1]["id"]
        result = self.provider.submit(SPEC, 3)
        self.assertEqual(result, {"backend": second, "job_id": JOB})
        self.assertEqual([p["backend_class_id"] for p in api.preparations.values()], [DEVICE, second])
        self.assertEqual(len(api.creates), 1)
        charge = api.creates[0]
        self.assertEqual(api.preparations[charge["job_preparation_id"]]["backend_class_id"], second)
        self.assertEqual((charge["organization_id"], charge["execution_plan_id"], charge["queue_priority_id"]),
                         (ORG, oq.PUBLIC, oq.STANDARD))

    def test_explicit_target_or_two_expensive_classes_never_reach_a_third(self):
        for selected, expected in ((None, 2), (DEVICE, 1), ("vendor:qpu", 1)):
            with self.subTest(selected=selected), patch.dict(os.environ, {"QUNBIT_OPENQUANTUM_BACKEND": selected or ""}):
                api = self.provider._api = MultiClassAPI()
                api.prices[api.devices[1]["id"]] = 3
                with self.assertRaisesRegex(oq.OpenQuantumUnavailable, "saldo Spark"):
                    self.provider.submit(SPEC, 3)
                self.assertEqual(len(api.preparations), expected)
                self.assertEqual(api.creates, [])

    def test_current_device_details_can_revoke_spark_before_fallback_upload(self):
        for field, value in (("status", "Offline"), ("accepting_jobs", False),
                             ("spark_available", False), ("spark_available", None)):
            with self.subTest(field=field, value=value):
                api = self.provider._api = MultiClassAPI()
                second = api.devices[1]["id"]
                api.details[second] = {**api.details[second], field: value}
                with self.assertRaisesRegex(oq.OpenQuantumUnavailable, "Spark"):
                    self.provider.submit(SPEC, 3)
                self.assertEqual([p["backend_class_id"] for p in api.preparations.values()], [DEVICE])
                self.assertEqual(sum(path == "/v1/jobs/upload" for _, _, path in api.calls), 1)
                self.assertEqual(api.creates, [])

    def test_detail_without_optional_flags_uses_the_verified_catalog_entry(self):
        api = self.provider._api = MultiClassAPI()
        second = api.devices[1]["id"]
        api.details[second] = {"id": second, "type": "QPU"}
        self.assertEqual(self.provider.submit(SPEC, 3)["backend"], second)
        self.assertEqual(len(api.creates), 1)

    def test_invalid_or_expired_quote_and_changed_balances_are_not_retryable_prices(self):
        for bad in ({"expires_at": "2000-01-01T00:00:00+00:00"}, {"organization_id": DEVICE},
                    {"backend_class_id": JOB}, {"shots": 1}):
            with self.subTest(bad=bad):
                api = self.provider._api = MultiClassAPI()
                api.quote.update(bad)
                with self.assertRaises(oq.OpenQuantumUnavailable):
                    self.provider.submit(SPEC, 3)
                self.assertEqual(len(api.preparations), 1)
                self.assertEqual(api.creates, [])
        for at, expected in ((2, 1), (3, 2)):
            with self.subTest(balance_read=at):
                api = self.provider._api = MultiClassAPI()
                valid = api.balances[0]
                api.balances = [valid] * (at-1) + [{**valid, "full_credits": 5}]
                with self.assertRaisesRegex(oq.OpenQuantumUnavailable, "Full"):
                    self.provider.submit(SPEC, 3)
                self.assertEqual(len(api.preparations), expected)
                self.assertEqual(api.creates, [])

    def test_expiry_during_first_quote_blocks_fallback_and_submission(self):
        api = self.provider._api = MultiClassAPI()
        with (patch.object(oq.time, "time", side_effect=lambda: 101 if api.preparations else 100),
              self.assertRaisesRegex(oq.OpenQuantumUnavailable, "caducado")):
            self.provider.submit({**SPEC, "valid_until_epoch": 101}, 3)
        self.assertEqual(len(api.preparations), 1)
        self.assertEqual(api.creates, [])

    def test_first_affordable_or_ambiguous_submission_is_a_single_physical_request(self):
        for first_price, fail, expected in ((1, False, 1), (1, True, 1), (3, True, 2)):
            with self.subTest(first_price=first_price, fail=fail):
                api = self.provider._api = MultiClassAPI()
                api.prices[DEVICE] = first_price
                if fail:
                    api.create_error = TimeoutError()
                    with self.assertRaises(oq.OpenQuantumSubmissionUnknown):
                        self.provider.submit(SPEC, 3)
                else:
                    self.assertEqual(self.provider.submit(SPEC, 3)["backend"], DEVICE)
                self.assertEqual(len(api.preparations), expected)
                self.assertEqual(len(api.creates), 1)

    def test_no_declaration_no_network(self):
        for key in ("QUNBIT_OPENQUANTUM_SPARK_ONLY_ORG", "QUNBIT_OPENQUANTUM_PUBLIC_CIRCUITS_ORG"):
            with self.subTest(key=key), patch.dict(os.environ, {key: DEVICE}):
                self.assertFalse(self.provider.readiness()["ready"])
                with self.assertRaises(oq.OpenQuantumUnavailable):
                    self.provider.submit(SPEC, 3)
        self.assertEqual(self.api.calls, [])

    def test_lost_balance_paid_pool_or_missing_data_blocks_even_after_preparation(self):
        initial = self.api.balances[0]
        for field in ({"spark_credits": 1.99}, {"full_credits": 1}, {"limited_credits": 1},
                      {"limited_pools": [{"amount": 1}]}, {"full_credits": None},
                      {"organization_id": DEVICE}, {"spark_credits": float("nan")}):
            with self.subTest(field=field):
                self.api.balances = [initial, {**initial, **field}]
                with self.assertRaises(oq.OpenQuantumUnavailable):
                    self.provider.submit(SPEC, 3)
                self.assertEqual(self.api.creates, [])

    def test_no_simulator_no_unavailable_miner(self):
        for field in ({"type": "Simulator"}, {"accepting_jobs": False}, {"spark_available": False},
                      {"status": "Offline"}):
            with self.subTest(field=field), patch.dict(self.api.device, field):
                with self.assertRaises(oq.OpenQuantumUnavailable):
                    self.provider.submit(SPEC, 3)
        self.assertFalse(any(path == "/v1/jobs/upload" for _, _, path in self.api.calls))

    def test_quote_checks_including_expired_and_unpriced(self):
        original = copy.deepcopy(self.api.quote)
        bad_plan = {"execution_plan_id": oq.PUBLIC, "queue_priorities": [
                    {"queue_priority_id": oq.STANDARD, "price_increase": 0}]}
        for field in ({"organization_id": DEVICE}, {"backend_class_id": ORG}, {"shots": 4},
                      {"status": "Expired"}, {"expires_at": "2000-01-01T12:00:00+00:00"},
                      {"expires_at": "2099-01-01T12:00:00"}, {"quote": [bad_plan]},
                      {"quote": [{**bad_plan, "price": 0, "execution_plan_id": "private"}]},
                      {"quote": [{**bad_plan, "price": 1, "queue_priorities": [
                                 {"queue_priority_id": oq.STANDARD}]}]}):
            with self.subTest(field=field):
                self.api.quote = {**original, **field}
                with self.assertRaises(oq.OpenQuantumUnavailable):
                    self.provider.submit(SPEC, 3)
                self.assertEqual(self.api.creates, [])

    def test_no_retry_after_unknown_create_and_terminal_rejection_on_expiry(self):
        self.api.create_error = TimeoutError("sensitive provider text")
        with self.assertRaises(oq.OpenQuantumSubmissionUnknown) as caught:
            self.provider.submit(SPEC, 3)
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertEqual(len(self.api.creates), 1)
        self.api.create_error = oq._Rejected(410)
        with self.assertRaises(oq.OpenQuantumUnavailable):
            self.provider.submit(SPEC, 3)
        self.assertEqual(len(self.api.creates), 2)

    def test_market_deadline_enforced_after_quote_before_billable_post(self):
        for deadline in (100, 99.99, float("nan"), None, True):
            with self.subTest(deadline=deadline), patch.object(oq.time, "time", return_value=100):
                with self.assertRaises(oq.OpenQuantumUnavailable) as caught:
                    self.provider.submit({**SPEC, "valid_until_epoch": deadline}, 3)
                self.assertTrue(caught.exception.definitely_not_submitted)
                self.assertTrue(self.api.calls[-1][-1].endswith("/balance"))
                self.assertEqual(self.api.creates, [])
        with patch.object(oq.time, "time", return_value=100):
            handle = self.provider.submit({**SPEC, "valid_until_epoch": 100.01}, 3)
            self.assertEqual(handle["job_id"], JOB)

    def test_poll_valid_counts_preserve_asymmetric_qiskit_order(self):
        self.api.device["status"] = "Offline"  # historical completed job may now be offline
        self.assertEqual(self.provider.poll(JOB, DEVICE), {"state": "completed", "counts": {"001": 2, "110": 1}})
        for status in ("Pending", "Queued", "Running"):
            self.api.job_status = status
            self.assertEqual(self.provider.poll(JOB, DEVICE), {"state": "pending", "counts": {}})
        self.api.job_status = "Canceled"
        self.assertEqual(self.provider.poll(JOB, DEVICE)["state"], "failed")

    def test_reject_foreign_hardware_fabricated_counts_and_bad_shots(self):
        for counts in ({"001": 2}, {"100": True, "010": 2}, {"10": 3}, {"001": 4, "110": -1},
                       {"counts": {"001": 3}}, {"001": .75, "110": .25}):
            self.api.counts = counts
            self.assertEqual(self.provider.poll(JOB, DEVICE), {"state": "failed", "counts": {}})
        self.api.counts = {"001": 3}
        self.api.device["type"] = "simulator"
        self.assertEqual(self.provider.poll(JOB, DEVICE)["state"], "failed")
        self.api.device["type"] = "QPU"
        for field in ("organization_id", "backend_class_id", "name"):
            with self.subTest(field=field), patch.dict(self.api.prepared, {field: "different"}):
                self.assertEqual(self.provider.poll(JOB, DEVICE)["state"], "failed")


@unittest.skipUnless(importlib.util.find_spec("openquantum_sdk_qiskit"), "SDK físico opcional")
class SDKContractTest(unittest.TestCase):
    def test_explicit_pair_has_priority_over_other_sdk_key_or_token(self):
        explicit = {"OPENQUANTUM_CLIENT_ID": "fixture-pair", "OPENQUANTUM_CLIENT_SECRET": "fixture-value",
                    "OPENQUANTUM_SDK_KEY": "unused-path", "OPENQUANTUM_TOKEN": "unused-token"}
        with patch.dict(os.environ, explicit):
            api = oq._API()
        self.addCleanup(api.session.close)
        self.assertEqual(api.auth.creds.client_id, "fixture-pair")

    def test_asymmetric_basis_matches_official_qiskit_plugin(self):
        from openquantum_sdk_qiskit.oq_backend import OpenQuantumBackend
        from qiskit import QuantumCircuit
        from qiskit.quantum_info import Statevector
        circuit = QuantumCircuit(3)
        circuit.x(0)
        probabilities = Statevector.from_instruction(circuit).probabilities_dict()
        self.assertEqual(probabilities, {"001": 1})
        with fixture_environment():
            provider = oq.OpenQuantum()
            provider._api = API()
            provider._api.counts = {"001": 3}
            result = provider.poll(JOB, DEVICE)
        self.assertEqual({k: n / 3 for k, n in result["counts"].items()}, probabilities)
        backend = Mock(spec=OpenQuantumBackend)
        self.assertEqual(OpenQuantumBackend._counts_bits_to_hex_keys(backend, result["counts"]), {"0x1": 3})

    def test_sdk_ids_and_hardware_compiler(self):
        from openquantum_sdk.enums import ExecutionPlanType, QueuePriorityType
        self.assertEqual(oq.PUBLIC, ExecutionPlanType.PUBLIC.value)
        self.assertEqual(oq.STANDARD, QueuePriorityType.STANDARD.value)
        for width in (2, 3):
            caps = {"n_qubits": width,
                    "native_ops": [{"name": op, "arity": arity} for op, arity in (
                        ("rz", 1), ("sx", 1), ("x", 1), ("cx", 2))],
                    "topology": {"directed_edges": False, "coupling_map": [
                        [i, i + 1] for i in range(width - 1)]}}
            qasm = oq._compile({**SPEC, "energies": SPEC["energies"][:1 << width]},
                               {"id": DEVICE, "constraint_data": caps}, API()).decode()
            self.assertTrue(qasm.startswith("OPENQASM 3.0;"))
            for bit in range(width):
                self.assertRegex(qasm, rf"meas\[{bit}\] = measure ")
            self.assertNotIn("diagonal", qasm.lower())

    def test_ready_checks_provider_signal_without_any_job_request(self):
        with fixture_environment():
            provider = oq.OpenQuantum()
            provider._api = API()
            self.assertTrue(provider.readiness()["ready"])
            self.assertEqual(len(provider._api.calls), 3)
            self.assertTrue(all(call[0] == "GET" for call in provider._api.calls))
