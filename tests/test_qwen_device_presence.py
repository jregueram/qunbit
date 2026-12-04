from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from backend.qwen_peer import request


class Readiness(unittest.TestCase):
    def test_idle_registration_model_and_limited_write_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data={"action":"peer_task","device_id":"test-install","device_name":"Redmi test"}
            self.assertEqual(request(root,"holder",data,100),{"task":None})
            request(root,"holder",data,105)
            data.pop("device_name")
            request(root,"holder",data,140)
            self.assertFalse((root/"qwen-final.sqlite3").exists())
            with closing(sqlite3.connect(root/"qwen-devices.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT model,first_seen,last_seen FROM devices").fetchall(),
                                 [("Redmi test",100,140)])

