import json
import sqlite3
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from learning.exit_trial import report, START
from scripts.tailnet_release import reconnected_config


class Release106(unittest.TestCase):
    def test_future_fill_hidden_at_cut(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE native_order_fills(request_id,receipt)")
            db.execute("INSERT INTO native_order_fills VALUES(?,?)",("future",json.dumps({"at":START+2,"fill":{"side":"buy","market":"fixture","quantity":"1"}})))
            self.assertEqual(report(db, START+1)["positions"], [])

    def test_gateway_only_retries_transient_status(self):
        for status in (502,403):
            error=HTTPError("https://test.invalid",status,"test",{},None)
            with patch("scripts.tailnet_release.private_config",side_effect=[error,{"mode":"paper"}]) as read, patch("scripts.tailnet_release.time.sleep"):
                if status==502:
                    self.assertEqual(reconnected_config("origin"),{"mode":"paper"})
                    self.assertEqual(read.call_count,2)
                else:
                    with self.assertRaises(HTTPError):
                        reconnected_config("origin")
                    self.assertEqual(read.call_count,1)
