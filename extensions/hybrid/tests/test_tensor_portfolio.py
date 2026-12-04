import itertools
import unittest

import numpy as np

from qunbit_extension.portfolio import portfolio_qubo
from qunbit_extension.tensor_portfolio import minimize_qubo


class TensorPortfolioTests(unittest.TestCase):
    def compare_brute(self, q, offset=0):
        result = minimize_qubo(q, offset)
        expected = min(np.asarray(bits) @ q @ bits + offset
                       for bits in itertools.product((0,1), repeat=len(q)))
        self.assertAlmostEqual(result["objective"], expected)
        return result

    def test_asymmetric_and_disconnected(self):
        rng = np.random.default_rng(42)
        for n in range(1,9):
            q = rng.normal(size=(n,n))
            q[rng.random((n,n)) < 0.6] = 0
            self.compare_brute(q,3.14)

    def test_sparse_chain_and_guardrails(self):
        q = -np.eye(100) + 2*np.eye(100,k=1)
        result = minimize_qubo(q,max_width=1)
        self.assertEqual(result["objective"],-50)
        self.assertEqual(result["elimination_width"],1)
        with self.assertRaisesRegex(ValueError,"width"):
            minimize_qubo(np.ones((8,8)),max_width=2)
        with self.assertRaisesRegex(ValueError,"storage"):
            minimize_qubo(q,max_bytes=1024)
        with self.assertRaisesRegex(ValueError,"storage"):
            minimize_qubo(np.ones((11,11)), max_bytes=5000)

    def test_portfolio_and_api(self):
        from fastapi.testclient import TestClient
        from qunbit_extension.api import create_app
        q, offset = portfolio_qubo([0.1,0.2,0.05,0.12],np.eye(4)*0.02,2,penalty=3)
        result = self.compare_brute(q,offset)
        self.assertEqual(result["bits"],[0,1,0,1])
        token = "test-token"*4
        client = TestClient(create_app(token=token))
        path = "/v1/portfolio/tensor-qubo"
        payload = {"matrix":q.tolist(),"offset":offset}
        self.assertEqual(client.post(path,json=payload).status_code,401)
        reply = client.post(path,json=payload,headers={"Authorization":"Bearer "+token})
        self.assertEqual(reply.status_code,200)
        self.assertEqual(reply.json()["bits"],result["bits"])
