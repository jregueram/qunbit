"""Direction injection touches only the initial technical result. Orders use an isolated fixture."""
from concurrent.futures import Future
from decimal import Decimal as D
from unittest.mock import patch
import unittest
from agents.analysts import technical
from paper_trading import hybrid_allocation as model
from scripts import diagnostic19 as diag
import test_native_signal_pipeline88 as fixture


class Directions(unittest.TestCase):
    def test_five_intervals(self):
        for end, expected in [(100,"hold"),(110,"buy"),(90,"sell")]:
            _, data=technical(dict(history={"X":[200,100,110,109,100,100,end]}))
            self.assertEqual(data["signals"]["X"], expected)
            self.assertAlmostEqual(data["change"]["X"],end/100-1)

    def test_same_prediction_and_execution_for_injected_first_side(self):
        # Same deterministic worker output in each replay. No model server or network.
        for mean, expected in [(.12, "native_rehearsal_fill"), (-.02, "native_hold"), (0., "native_hold")]:
            outputs = []
            for side in ("hold","buy","sell"):
                env = fixture.Pipeline()
                env.setUp()
                job = Future()
                job.set_result(dict(forecast={"combined_return_prediction":mean},
                                    variance=.01,risk_aversion=45))
                calls, predictions = [], []
                def record(**args):
                    answer=model.propose(**args)
                    predictions.append((args["side"], answer["forecast_used"], answer["target_fraction"]))
                    return answer
                class Registry(fixture.Registry):
                    def committee_for_external(self,*args,**kwargs):
                        calls.append((args,kwargs))
                        return super().committee_for_external(*args,**kwargs)
                try:
                    with patch("paper_trading.native_signal_pipeline.technical",
                               return_value=("",{"signals":{"kraken:XUSD":side}})), patch.object(
                                   model,"_job",return_value=job) as submit:
                        result=env.run_pipeline(record,registry=Registry(),execute=True)
                    self.assertEqual(predictions[0][0], "buy" if side=="hold" else side)
                    self.assertEqual(result["status"],expected)
                    self.assertEqual(len(calls), int(mean>0))
                    outputs.append(([c.args[0] for c in submit.call_args_list], [x[1:] for x in predictions],
                                    calls,result.get("receipt",{}).get("fill"),env.e.verify()["fills"]))
                finally:
                    env.doCleanups()
            self.assertEqual(outputs[0],outputs[1])
            self.assertEqual(outputs[1],outputs[2])

    def test_direct_propose_three_sides(self):
        job=Future()
        job.set_result(dict(forecast={"combined_return_prediction":.03},variance=.01,risk_aversion=6))
        with patch.object(model,"_job",return_value=job):
            forecasts=[model.propose(symbol="kraken:XUSD",closes=[(j,10.) for j in range(60)],as_of=60,
                          position_fraction=.01,cash_fraction=.9,spread_fraction=.001,fee_fraction=.002,
                          committee={},side=s) for s in ("hold","buy","sell")]
        self.assertEqual(forecasts[0],forecasts[1])
        self.assertEqual(forecasts[1],forecasts[2])


class Replay(unittest.TestCase):
    def test_no_hindsight_at_exit(self):
        prices=[(20,D(".1")),(75,D(".2")),(76,D("1.3"))]
        self.assertEqual(diag.alternatives(prices,10,D("20"),D("-1")),
                         {"time60":D(".2"),"time300":D("-1"),"target1":D(".2")})

    def test_no_price_without_size_or_time(self):
        with self.assertRaises(ValueError):
            diag.raw([dict(quantity="3",price="10")],D(4))
        entry=dict(market="x",currency="USD",at=100,rules={},increment=".01",slippage=".0005")
        with self.assertRaisesRegex(ValueError,"late"):
            diag.verify_probe("x",entry,dict(currency="USD",received=399),400,402)

