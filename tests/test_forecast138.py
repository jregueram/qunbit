import json
import sqlite3
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from engines.quantum import iqm_free as iq
from engines.quantum.ibm_provider import IBMOpen, OpenPlanUnavailable
from learning.quote_forecast138 import project, observe
from learning.quantum_pairs138 import compare


class PairedTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""create table probes(epoch,cycle,market,decided,due,entry,state,measured,outcome)""")
        self.sample = dict(backend="ibm_fez", market="kraken:ABCUSD", last_close=300,
                           input_hash="x", known=301, formed=302, received=320)
        self.item = dict(classical_optima=[0], physical_mode=2)

    def insert(self, t, state="measured", level=None, qty="2"):
        data = dict(at=t, seen=t-1, levels=[dict(at=t-1 if level is None else level)],
                    size_basis="ten_quote_units", quantity="2", cost="10", currency="USD")
        outcome = dict(received=t+301, quantity=qty, net_profit="0.03")
        self.db.execute("insert into probes values(?,?,?,?,?,?,?,?,?)",
                        ("e", t, self.sample["market"], t, t+300, json.dumps(data),
                         state, t+302, json.dumps(outcome)))

    def pair(self, now=950):
        return compare(self.db, "e", self.sample, self.item, now)

    def test_matched_fixed_ticket_after_receipt(self):
        self.insert(319)
        self.insert(335, level=319)
        self.insert(340)
        self.assertEqual(self.pair(641)["state"], "pending")
        pair = self.pair()
        self.assertEqual((pair["entry"], pair["cpu_net_bps"], pair["qpu_net_bps"]), (340,0,30))
        self.item.update(classical_optima=[1], physical_mode=0)
        self.assertEqual(self.pair()["cpu_net_bps"], 30)
        self.assertEqual(self.pair()["qpu_net_bps"], 0)

    def test_no_cherry_picking_after_missing_exit(self):
        self.insert(332,"exit_depth_unavailable")
        self.insert(340)
        self.assertEqual(self.pair()["state"], "missing")

    def test_partial_mismatch(self):
        self.insert(340, qty="1")
        self.assertEqual(self.pair()["state"], "missing")

    def test_expiry_tie_and_late_receipt(self):
        self.insert(601)
        self.assertEqual(self.pair()["state"], "no_matching_probe")
        self.sample.update(received=600)
        self.assertEqual(self.pair()["state"], "late")
        self.item.update(physical_mode=None)
        self.assertEqual(self.pair()["state"], "tie")


class AnchorTests(unittest.TestCase):
    def test_estimate(self):
        self.assertAlmostEqual(project(100,100,102,.02)["anchor"],.01)
        for args in [(0,1,1,0),(1,3,2,0),(1,1,1,float("nan"))]:
            with self.assertRaises(ValueError):
                project(*args)

    def test_capture_is_optional(self):
        bars = [(0,99,1),(300,100,301)]
        book = NS(bids=[NS(at=310,price=100,quantity=2)],
                  asks=[NS(at=311,price=102,quantity=1)],received=312)
        signal = dict(source_at=300,method="ridge_pqfm_cpu",forecast_used=.02,input_digest="a"*64)
        decision = dict(forecast=signal)
        before = json.dumps(decision)
        self.assertFalse(observe(bars,book,decision,313)["order_authority"])
        self.assertEqual(json.dumps(decision),before)
        for t in (309,371,600):
            self.assertIsNone(observe(bars,book,decision,t))
        self.assertIsNone(observe(bars,book,{},313))
        buy = dict(decision=dict(evidence=dict(native_forecast=dict(model_method=signal["method"],
                   entry_reference=dict(closed_at=300),mean=.02,model_input_digest="b"*64))))
        self.assertAlmostEqual(observe(bars,book,buy,313)["returns"]["anchor"],.01)
        book.bids[0].quantity = 0
        self.assertIsNone(observe(bars,book,buy,313))


class RotationTests(unittest.TestCase):
    def test_ibm_bounded_and_verified(self):
        def device(name, queue, mock=False):
            return NS(name=name, is_mock=mock, configuration=lambda:NS(simulator=False),
                      status=lambda:NS(operational=True,pending_jobs=queue))
        obj = IBMOpen.__new__(IBMOpen)
        obj.instance, obj.circuits, obj.service = "open",None,Mock()
        obj.service.active_instance.return_value = "open"
        obj.backend = device("kingston",1)
        obj.service.backends.return_value = [device("fake",0,True),device("fez",5)]
        obj.prefer_alternate("kingston")
        self.assertEqual(obj.backend.name,"kingston")
        obj.service.backends.return_value = [device("fez",4)]
        obj.prefer_alternate("kingston")
        self.assertEqual(obj.backend.name,"fez")
        obj.service.active_instance.return_value = "other"
        with self.assertRaises(OpenPlanUnavailable):
            obj.prefer_alternate("fez")
        self.assertFalse(obj.service.run.called)

    def test_iqm_catalogue_rotation(self):
        uid = "34ed489b-a399-42ae-877c-c9f01c3c05cd"
        devices = [dict(alias=x,id=uid) for x in ("garnet","emerald")]
        with patch("requests.get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = dict(quantum_computers=devices)
            self.assertEqual(iq._catalog("garnet","test","garnet")[0],"emerald")
            self.assertEqual(iq._catalog("garnet","test","emerald")[0],"garnet")
            devices.pop()
            self.assertEqual(iq._catalog("garnet","test","garnet")[0],"garnet")
            get.return_value.status_code = 403
            with self.assertRaises(iq.IQMUnavailable):
                iq._catalog("garnet","test","garnet")

class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.book = NS(bid=100,ask=100,bid_size=3,ask_size=3,bid_at=310,ask_at=310,received_at=311)
        self.signal = dict(method="ridge_pqfm_cpu",source_at=300,forecast_used=.01,
                           input_digest="d"*64,forecast=dict(classical_prediction=-.01))

    def apply(self, side="buy", scope="owner", now=312, operational=True):
        from learning.quote_forecast138 import adjust_entry
        return adjust_entry(side,scope,operational,self.signal,[(300,100,301)],self.book,
                            now,.002,.1,.3)

    def test_owner_buy_only(self):
        target,trace = self.apply()
        self.assertAlmostEqual(target,.25)
        self.assertEqual(trace["below_floor"],["classical","anchor"])
        self.assertFalse(trace["physical_qpu"])
        for kw in [dict(side="sell"),dict(scope="other"),dict(operational=False),
                   dict(now=310),dict(now=400),dict(now=600)]:
            self.assertEqual(self.apply(**kw),(.3,None))
        self.signal.update(source_at=0)
        self.assertEqual(self.apply(),(.3,None))

    def test_preserves_inventory_and_never_raises_exposure(self):
        for v in [-.05,-.001,0,.001,.1]:
            for mean in [.01,.06,.10]:
                self.signal.update(forecast_used=mean,forecast=dict(classical_prediction=v))
                target,trace=self.apply()
                self.assertLessEqual(target,.3)
                self.assertGreaterEqual(target,.25)
                self.assertIn(trace["factor"],(.75,.875,1.))
        self.assertEqual(self.apply()[0],.3)
        self.signal["forecast"]["classical_prediction"]=float("nan")
        self.assertEqual(self.apply(),(.3,None))

    def test_falling_price_does_not_inflate_forecasts(self):
        self.book.bid=self.book.ask=95
        self.assertEqual(self.apply()[1]["factor"],.75)
