import itertools
import unittest

import numpy as np

from qunbit_extension.informed_mis import quantum_informed_mis


class InformedMISTests(unittest.TestCase):
    def test_irreducible_cycle_and_api(self):
        from fastapi.testclient import TestClient
        from qunbit_extension.api import create_app
        token = "local-test-only-" * 3
        client = TestClient(create_app(token=token))
        graph = np.roll(np.eye(6, dtype=int), 1, axis=1)
        graph = graph + graph.T
        url = "/v1/portfolio/quantum-informed-mis"
        self.assertEqual(client.post(url, json={"adjacency":graph.tolist()}).status_code, 401)
        for strategy in ("inset", "outset"):
            r = client.post(url, headers={"Authorization": "Bearer " + token},
                            json={"adjacency": graph.tolist(), "strategy": strategy})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["steps"])
            self.assertEqual(r.json()["exact_size"], 3)
            self.assertEqual(r.json()["gap"], 0)

    def test_random_graphs_independent_reference(self):
        rng = np.random.default_rng(42)
        for n in range(1, 10):
            upper = np.triu(rng.random((n,n)) < 0.4, 1)
            graph = upper | upper.T
            result = quantum_informed_mis(graph)
            expected = max(k for k in range(n+1) if any(
                all(not graph[a,b] for a,b in itertools.combinations(group,2))
                for group in itertools.combinations(range(n),k)))
            self.assertEqual(result["exact_size"], expected)
            self.assertTrue(all(not graph[a,b] for a,b in itertools.combinations(result["selected"],2)))
