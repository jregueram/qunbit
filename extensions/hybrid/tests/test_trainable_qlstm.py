import importlib.util
import json
import unittest
from datetime import datetime, timedelta, timezone

import numpy as np

from qunbit_extension.qlstm import TrainableQuantumLSTM, forecast_next_return


class RecurrentForecastTests(unittest.TestCase):
    def setUp(self):
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.times = [base + timedelta(days=i) for i in range(24)]
        self.X = np.sin(np.arange(20) * .5)[:, None]
        self.y = np.cos(np.arange(20) * .5)

    def test_train_all_gates_and_restore_recurrent_state(self):
        model = TrainableQuantumLSTM(2, seed=3)
        initial = model.parameters.copy()
        model.fit(self.X, self.y, observed_at=self.times[:20], labels_at=self.times[1:21],
                  as_of=self.times[20], epochs=3)
        self.assertLess(model.losses[-1], model.losses[0])
        self.assertTrue(np.all(np.any(model.parameters != initial, axis=(1, 2, 3))))
        restored = model.restore(json.loads(json.dumps(model.checkpoint())))
        np.testing.assert_array_equal(model.predict(self.X[:2], reset=False),
                                      restored.predict(self.X[:2], reset=False))

    def test_fit_rejects_unrevealed_label(self):
        with self.assertRaises(ValueError):
            TrainableQuantumLSTM(2).fit(self.X, self.y, observed_at=self.times[:20],
                labels_at=self.times[1:21], as_of=self.times[19], epochs=1)

    @unittest.skipUnless(importlib.util.find_spec("fastapi") and importlib.util.find_spec("httpx"), "optional API dependencies")
    def test_endpoint_prefix_and_provenance(self):
        from fastapi.testclient import TestClient
        from qunbit_extension.api import create_app
        token = 'q' * 24
        c = TestClient(create_app(token))
        close = (100 + 2 * np.sin(np.arange(12) * .4)).tolist()
        times = [t.isoformat() for t in self.times[:12]]
        payload = dict(closes=close, timestamps=times, as_of=times[9], epochs=1)
        route = "/v1/forecast/qlstm"
        self.assertEqual(c.post(route, json=payload).status_code, 401)
        reply = c.post(route, json=payload, headers={"Authorization": "Bearer " + token})
        self.assertEqual(reply.status_code, 200, reply.text)
        actual = reply.json()
        self.assertEqual(actual["backend"], "numpy_statevector_cpu")
        self.assertEqual(actual["training_examples"], 8)
        close[-1] *= 100
        self.assertEqual(actual, forecast_next_return(close, times, times[9], epochs=1))
