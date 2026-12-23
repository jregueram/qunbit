import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
from unittest.mock import patch
from agents import model_router_v2 as router, role_advisory as a
from agents.role_inference import Choices
from engines.inference.ollama_local import MODELS


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.base = MODELS["automation"]
        self.models = {name:dict(digest=name,mib=3000) for name in MODELS.values()}

    def choose(self, role, *, quality=None, free=12000, **kw):
        return router.choose([role], a.assignment(role)["model"],quality or {},{},self.models,[],free,**kw)

    def test_priority_math_and_protection(self):
        self.assertEqual(self.choose(13,retry=True)[0],MODELS["director"])
        self.assertNotIn(self.choose(26,retry=True,complex_task=True)[0],router.LIGHT)
        self.assertEqual(self.choose(14,free=1500)[0],None)
        self.assertEqual(self.choose(14,quality={(14,self.base):(13,15)})[0],self.base)
        self.assertNotEqual(self.choose(14,quality={(14,self.base):(1,15)})[0],self.base)

    def test_receipt_account_scope_expiry_and_tampering(self):
        with TemporaryDirectory() as directory, closing(a.connect(directory)) as db:
            row=dict(role=14,fingerprint="abc",cycle="100",attempts=0,requested_model=self.base)
            with patch.object(router,"inventory",return_value=(self.models,[])):
                route=router.plan(db,[row],[{"id":14}],self.base,123,"refresh",False)
            self.assertTrue(router.verified(route,row,route["selected"]))
            self.assertFalse(router.verified(dict(route,reason="tampered"),row,route["selected"]))
            self.assertFalse(router.verified(route,dict(row,cycle="101"),route["selected"]))
            key=router.cache_key(directory,route,[{"id":14}])
            self.assertNotEqual(key,router.cache_key(directory+"x",route,[{"id":14}]))
            router.remember(key,100,Choices({14:"B"}),"100")
            self.assertEqual(router.cached(key,110)[14],"B")
            self.assertTrue(router.cached(key,110).performance["cache_hit"])
            self.assertIsNone(router.cached(key,400))
            self.assertIsNone(router.cache_key(directory,dict(route,priority=True),[]))

    def test_late_or_cached_is_not_new_evidence(self):
        with TemporaryDirectory() as directory, closing(a.connect(directory)) as db:
            with db:
                for cycle,finished,cached in [("1",20,True),("2",23,False),("3",28,False)]:
                    db.execute("INSERT INTO role_choices VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (cycle,14,10,router.CHECK,"q","{}",self.base,"A","A",1,"[]"))
                    db.execute("INSERT INTO batch_attempts VALUES(NULL,?,?,?,?,?,?,?,?)",
                               (cycle,self.base,"[14]",10,finished,"received","1/1",json.dumps(dict(cache_hit=cached))))
            self.assertEqual(router.history(db,[14],25)[0][14,self.base],[1,1])
            stats=router.status(directory,now=25)
            self.assertEqual((stats["valid_inferences"],stats["cache_hits"]),(1,1))
