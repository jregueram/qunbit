import base64
from contextlib import closing
import json
from pathlib import Path
import tempfile
import sqlite3
import unittest

from backend.private_exports import CHUNK, request
from backend.identity import Denied


class PrivateDownloads(unittest.TestCase):
    def setUp(self):
        from tests.test_api import Access
        self.api=Access()
        self.api.setUp()
        self.addCleanup(self.api.doCleanups)
        self.root=self.api.directory
        self.path="/api/export/json"

    def post(self,body,client=None,**kwargs):
        return self.api.post(client or self.api.pc,self.path,body,**kwargs)

    def test_owner_only_immutable_large_file_retries_and_resume(self):
        body={"kind":"operations"}
        self.assertEqual(self.post(body).status_code,401)
        self.api.register()
        self.assertEqual(self.post(body,origin="https://invalid.example").status_code,403)
        target=self.root/"operaciones_qunbit.json"
        original=json.dumps({"operations":[{"note":"ñ"*int(CHUNK*.8)}]},ensure_ascii=False).encode()
        target.write_bytes(original)
        desc=self.post(body).json
        self.assertEqual(desc["size"],len(original))
        replacement=target.with_suffix(".tmp")
        replacement.write_bytes(b'{"operations":[]}')
        replacement.replace(target)
        data=self.post({"id":desc["id"],"offset":0}).json
        self.assertEqual(data,self.post({"id":desc["id"],"offset":0}).json)
        self.assertEqual(self.post({"id":desc["id"],"offset":0},client=self.api.tablet).status_code,401)
        # Reinstantiate the service directly with the same authority and account.
        owner=self.api.get(self.api.pc,"/api/me").json
        from types import SimpleNamespace
        resumed=request(SimpleNamespace(directory=self.root),owner,{"id":desc["id"],"offset":data["next"]},self.root)
        self.assertEqual(base64.b64decode(data["data"])+base64.b64decode(resumed["data"]),original)
        with self.assertRaises(Denied):
            request(self.api.engine,dict(owner,email="someone@example.com"),{"id":desc["id"],"offset":0},self.root)
        self.assertEqual(self.post({"id":desc["id"],"offset":True}).status_code,400)
        self.assertEqual(self.post({"id":desc["id"],"offset":len(original)+1}).status_code,400)
        self.assertEqual(self.post({"id":"../private","offset":0}).status_code,400)

    def test_learning_history_and_model_are_exported_without_secrets_or_identity(self):
        self.api.register()
        p=self.root/"forward-model-comparison.sqlite3"
        with closing(sqlite3.connect(p)) as db,db:
            db.execute("CREATE TABLE model_routes(seq,symbol,revision,effective,trial,action,route,payload,api_key)")
            db.execute("CREATE TABLE secrets(token)")
            db.execute("INSERT INTO model_routes VALUES(1,'ETH','v1',1,'x','promote','ridge',?,?)",
                       (json.dumps({"weights":[.1,.2],"credentials":{"secret":"never-export"}}),"never-export"))
        desc=self.post({"kind":"learning"}).json
        data=base64.b64decode(self.post({"id":desc["id"],"offset":0}).json["data"])
        self.assertNotIn(b"never-export",data)
        self.assertNotIn(b"identity.sqlite",data)
        obj=json.loads(data)
        model=obj["databases"][p.name]["tables"]["model_routes"][0]
        self.assertEqual(model["payload"],{"weights":[.1,.2]})
        self.assertEqual(obj["databases"]["public-learning.sqlite3"]["status"],"missing")
