import unittest
from backend.station import fingerprint
from scripts.settled_evidence import bind


class OrderEvidence(unittest.TestCase):
    def setUp(self):
        intent=dict(epoch_sha256="test")
        sha=fingerprint(intent)
        self.fill=dict(intent_sha256=sha,epoch_sha256="test",request_id="id",at=12,
                       fill=dict(market="market",side="buy",price="1",quantity="4"))
        self.data=dict(action="pass",at=11,side="buy",market="market",physical=[],
            evidence=dict(native_forecast=dict(model_method="ridge_pqfm_cpu")),
            native_authorization=dict(account_scope="owner",intent_sha256=sha,intent=intent),
            pretrade_consensus=dict(request_id="id",seq=1,hp_opinion="PASS",status="timely",
                                    started=10,finished=11,expires=13))
        self.sha=fingerprint(self.data)

    def test_simulation_not_physical(self):
        result=bind(self.fill,self.data,1,self.sha)
        self.assertEqual((result["method"],result["physical_references"]),("ridge_pqfm_cpu",0))

    def test_other_receipt_or_late(self):
        for k,v in [("at",13),("request_id","other"),("epoch_sha256","other")]:
            with self.assertRaises(ValueError):
                bind(dict(self.fill,**{k:v}),self.data,1,self.sha)

    def test_changed_decision(self):
        with self.assertRaises(ValueError):
            bind(self.fill,dict(self.data,physical=["false"]),1,self.sha)
        self.data["native_authorization"]["intent"]["extra"]=1
        with self.assertRaises(ValueError):
            bind(self.fill,self.data,1,fingerprint(self.data))

