import importlib.util
import unittest

import numpy as np

from qunbit_extension.qsp_pricing import _hadamard_probability, european_qsp
from qunbit_extension.valuation import binomial_option_price


PARAMS = dict(spot=103., strike=100., volatility=.21, rate=.035, dividend=.005,
              observed_at="2024-01-02T18:00:00Z", as_of="2024-01-02T19:00:00Z",
              expires_at="2024-07-02T19:00:00Z", steps=32, degree=24)


class QSPPricingTest(unittest.TestCase):
    def test_interference_matches_signed_polynomial_expectation(self):
        x = np.array([-1., -.71, .2, .82, 1.])
        probabilities = np.array([.05,.15,.3,.2,.3])
        for coefficients in ([.4],[-1., .4, 0., -.2],[.5,-.4,.15,.12,.1]):
            coefficients = np.array(coefficients)
            p0, scale = _hadamard_probability(x, probabilities, coefficients)
            self.assertTrue(0 <= p0 <= 1)
            self.assertAlmostEqual(scale*(2*p0-1), probabilities @ np.polynomial.chebyshev.chebval(x,coefficients), places=13)

    def test_discounted_payoff_and_independent_lattice(self):
        for side in ("call","put"):
            result = european_qsp(**PARAMS, option=side)
            direct = binomial_option_price(103.,100.,182/365,.035,.21,dividend=.005,option=side,steps=32)
            self.assertAlmostEqual(result["binomial_reference"], direct, places=10)
            self.assertLessEqual(abs(result["qsp_price"]-direct),
                                 result["discounted_grid_max_payoff_error"]+1e-10)
            self.assertFalse(result["physical_qpu"])
            self.assertFalse(result["execution_authorized"])
            self.assertEqual(result["observed_zeros"], european_qsp(**PARAMS,option=side)["observed_zeros"])

    def test_zero_payoff_and_linear_payoff(self):
        zero = european_qsp(**{**PARAMS, "strike": 100000})
        self.assertEqual(zero["qsp_price"],0.)
        linear = european_qsp(**{**PARAMS,"strike":.01,"degree":1})
        self.assertAlmostEqual(linear["qsp_price"], linear["binomial_reference"], places=10)

    def test_invalid_cutoff_and_impossible_lattice(self):
        for overrides in ({"observed_at":"2024-06-01T10:00:00Z"}, {"as_of":"2024-10-01T00:00:00Z"},
                          {"volatility":0.}, {"degree":65},{"rate":4., "volatility":.001}):
            with self.assertRaises(ValueError):
                european_qsp(**{**PARAMS,**overrides})

    @unittest.skipUnless(importlib.util.find_spec("fastapi") and importlib.util.find_spec("httpx"),"optional API dependencies")
    def test_authenticated_api(self):
        from fastapi.testclient import TestClient
        from qunbit_extension.api import create_app
        token = "test-only" * 4
        with TestClient(create_app(token)) as client:
            path = "/v1/valuation/european-qsp"
            self.assertEqual(client.post(path,json=PARAMS).status_code,401)
            auth = {"Authorization": "Bearer " + token}
            response = client.post(path, headers=auth, json=PARAMS)
            self.assertEqual(response.status_code,200,response.text)
            self.assertAlmostEqual(response.json()["qsp_price"],european_qsp(**PARAMS)["qsp_price"])
            self.assertEqual(client.post(path,headers=auth,json={**PARAMS,"degree":200}).status_code,422)
