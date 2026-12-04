import json
import unittest
from unittest.mock import Mock, patch

import requests

from engines.quantum.quandela_cloud import HOST, QuandelaCloud


def response(code, body=None):
    value = Mock(status_code=code)
    value.json.return_value = body
    return value


PLATFORM = "qpu:belenos"
DETAILS = {
    "type": "qpu",
    "status": "Available",
    "specs": {
        "constraints": {
            "min_photon_count": 1,
            "max_photon_count": 4,
            "min_mode_count": True,
        }
    },
}


class QuandelaReadOnlyTests(unittest.TestCase):
    def probe(self, replies, platform=PLATFORM, token="local-test-secret"):
        with (
            patch.dict(
                "os.environ",
                {"QUNBIT_QUANDELA_TOKEN": token, "QUNBIT_QUANDELA_PLATFORM": platform},
            ),
            patch("engines.quantum.quandela_cloud.requests.Session") as factory,
        ):
            session = factory.return_value.__enter__.return_value
            session.get.side_effect = replies
            result = QuandelaCloud().readiness()
        if token:
            self.assertNotIn(token, json.dumps(result))
        self.assertFalse(result["submission_enabled"])
        self.assertIsNone(result["shot_capacity"])
        self.assertTrue(all(call[0] == "get" for call in session.method_calls))
        for request in session.get.call_args_list:
            self.assertTrue(request.args[0].startswith(HOST + "/api/"))
            self.assertFalse(request.kwargs["allow_redirects"])
            self.assertEqual(
                request.kwargs["headers"]["Authorization"], f"Bearer {token}"
            )
        return result, [call.args[0] for call in session.get.call_args_list]

    def test_missing_token_or_untrusted_platform_does_not_contact_cloud(self):
        self.assertEqual(self.probe([], token="")[0]["state"], "no_token")
        for platform in [
            "",
            "sim:belenos",
            "qpu:../../../tokens",
            "https://example.com/qpu:belenos",
        ]:
            self.assertEqual(
                self.probe([], platform),
                (
                    {
                        "backend": None,
                        "ready": False,
                        "state": "invalid_platform",
                        "reason": "Selecciona la plataforma física qpu: de tu cuenta Quandela.",
                        "submission_enabled": False,
                        "shot_capacity": None,
                    },
                    [],
                ),
            )

    def test_readable_qpu_and_free_queue_never_imply_a_free_submission_or_samples(self):
        result, calls = self.probe(
            [
                response(200, DETAILS),
                response(
                    200,
                    {
                        "max_jobs_in_queue": 1,
                        "num_jobs_in_queue": 0,
                        "paid_offer": False,
                    },
                ),
            ]
        )
        self.assertEqual(
            calls,
            [
                HOST + "/api/platforms/qpu%3Abelenos/processor",
                HOST + "/api/jobs/availability",
            ],
        )
        self.assertTrue(result["ready"])
        self.assertEqual(result["state"], "read_only")
        self.assertEqual(result["platform_status"], "available")
        self.assertEqual(result["queue_slots"], 1)
        self.assertEqual(
            result["constraints"], {"min_photon_count": 1, "max_photon_count": 4}
        )

    def test_legacy_processor_endpoint_and_unknown_queue(self):
        typed = dict(DETAILS, status="local-test-secret", company="local-test-secret")
        for bad in [
            response(403),
            response(200, {"max_jobs_in_queue": 1, "num_jobs_in_queue": False}),
            requests.Timeout("local-test-secret"),
        ]:
            report, calls = self.probe([response(404), response(200, typed), bad])
            self.assertEqual(calls[1], HOST + "/api/platform/qpu%3Abelenos")
            self.assertTrue(report["ready"])
            self.assertIsNone(report["platform_status"])
            self.assertIsNone(report["queue_slots"])

    def test_auth_failure_redirect_transient_error_and_wrong_hardware(self):
        for r, state in [
            (response(401), "access_denied"),
            (response(403), "access_denied"),
            (response(302), "unavailable"),
            (response(503), "unavailable"),
            (requests.Timeout("local-test-secret"), "unavailable"),
            (response(200, {"type": "simulator", "specs": {}}), "unverified"),
            (response(200, dict(DETAILS, name="qpu:other")), "unverified"),
            (response(200, {"type": "qpu", "specs": "invalid"}), "unverified"),
        ]:
            report, calls = self.probe([r])
            self.assertFalse(report["ready"])
            self.assertEqual(report["state"], state)
            self.assertEqual(len(calls), 1)
