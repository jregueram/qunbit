import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from backend.qwen_peer import request
from backend.identity import Denied


class RenderedReceipt(unittest.TestCase):
    def test_owner_known_device_genuine_receipt_only_and_first_display_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            request(root,"owner",{"action":"peer_task","device_id":"redmi"},100)
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as book, book:
                book.execute("CREATE TABLE market_fills(note TEXT)")
                book.execute("INSERT INTO market_fills VALUES('genuine test fill')")
            payload=dict(action="peer_render",device_id="redmi",receipt_id="market-1")
            self.assertTrue(request(root,"owner",payload,101)["accepted"])
            self.assertTrue(request(root,"owner",payload,110)["accepted"])
            for subject,b in [("other",payload),("owner",dict(payload,receipt_id="market-2")),
                              ("owner",dict(payload,device_id="second"))]:
                with self.assertRaises(Denied):request(root,subject,b,111)
            with closing(sqlite3.connect(root/"qwen-devices.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT receipt,at FROM widget_receipts").fetchall(),[("market-1",101)])
