import unittest
from decimal import Decimal as D

from agents.quantum_allocation import AUTONOMOUS_TARGETS, TARGETS, allocation, buy_cap
from engines.quantum import belenos_live, provider_live
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum.physical import bar_hash
from paper_trading.buy_inputs import matching_prefix
from paper_trading.v2_market import Book, stamp
from paper_trading.v2_opportunities import scan
from tests.test_v2_quantum import END, bars


class AutonomousQpuTests(unittest.TestCase):
    def test_domain_and_hash_are_versioned(self):
        series = bars([100*(1.001**i) for i in range(32)])
        inputs = dict(bars={"BTC":series},asof=stamp(END),source="causal-test")
        for version, targets in ((2,TARGETS),(3,AUTONOMOUS_TARGETS)):
            op = allocation(dict(inputs,model_version=version))[1]["allocation"]
            self.assertEqual(op["targets_pct"],list(targets))
            self.assertEqual(buy_cap(op,"BTC",END),targets[-1])
            fp = bar_hash("BTC",inputs["source"],series,autonomous=version==3)
            self.assertEqual(matching_prefix(fp,"BTC",inputs["source"],series)[1],version)

    def test_providers_cannot_reinterpret_historical_states(self):
        spec = dict(energies=[1.0]*7+[0.],probabilities=[0.0]*7+[1.0])
        for version,targets in ((2,TARGETS),(3,AUTONOMOUS_TARGETS)):
            spec.update(targets_pct=list(targets),model_version=version)
            for provider in provider_live.PROVIDERS:
                shots=provider_live.shots_for(provider)
                result=provider_live.quality(spec,{"111":shots},provider=provider)
                self.assertEqual(result["target_pct"],targets[-1],result)
            result=belenos_live.physical_quality(spec,{"111":provider_live.SHOTS},provider_live.SHOTS)
            self.assertEqual(result["target_pct"],targets[-1],result)
            shots=1024
            quality=evaluate_readout(spec["energies"],spec["probabilities"],{"111":shots},shots,
                                     targets=targets,model_version=version)
            self.assertEqual(quality["target_pct"],targets[-1])
        self.assertFalse(evaluate_readout(spec["energies"],spec["probabilities"],{"111":1024},1024,
                                         targets=AUTONOMOUS_TARGETS,model_version=2)["accepted"])

    def test_physical_transport_receipt_cannot_cross_profiles(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from engines.quantum.physical import Physical
        from engines.quantum.setup_ibm import save_policy
        from tests.test_physical_quantum import FixtureDevice
        series = {"BTC": bars([100*(1.01**i) for i in range(32)])}
        now = END+2
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_policy(directory, enable=True)
            device = FixtureDevice()
            q = Physical(directory, factory=lambda:device, clock=lambda:now)
            def prepare(version):
                inputs = dict(bars=series, source="fixture", asof=stamp(now), model_version=version)
                return q.prepare(allocation(inputs)[1]["allocation"], series)
            op = prepare(3)
            q.request(op["proposal_batch_hash"], "BTC", "buy", .02, .003)
            q.tick()
            q.tick()
            op = prepare(3)
            self.assertTrue(op["hardware"]["applicable"])
            self.assertEqual(op["assets"]["BTC"]["physical_target_pct"],100)
            self.assertFalse(prepare(2)["hardware"]["applicable"])
            self.assertEqual(len(device.sent),1)

    def test_dynamic_ceiling_and_fees(self):
        book=Book(D("100.299"),D("100.301"),D(9999),D(9999),100,100,100)
        args=dict(now=100,signal="buy",cash_chf=10000,equity_chf=10000,held_units=0,can_buy=True,
                  autonomous=True,allocation_fraction=.9,physical_target_pct=50)
        chosen=scan("BTC",[97]*32,book,**args)["selected"]
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["target_pct"],50)
        self.assertGreater(chosen["fee_chf"],0)
        self.assertIsNone(scan("BTC",[97]*32,book,**dict(args,physical_target_pct=0))["selected"])
        sell=dict(args,signal="sell",held_units=80,cash_chf=2000,physical_target_pct=50)
        order=scan("BTC",[103]*32,book,**sell)["selected"]
        self.assertIsNotNone(order)
        self.assertLess(float(order["quantity"]),31)
        self.assertGreater(float(order["quantity"]),29)
        self.assertGreater(order["fee_chf"],0)
