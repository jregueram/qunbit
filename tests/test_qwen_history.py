from pathlib import Path
import tempfile
import unittest

from backend.identity import Denied
from backend.qwen_history import page
from learning.qwen_rules import record_decision


class QwenHistory(unittest.TestCase):
    def test_pagination_snapshot_retry_and_revised_decisions(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for i in range(19):
                r=dict(at=i,market="gate:BTC",side="buy",action="pass",physical=[])
                record_decision(root,"key",r)
            record_decision(root,"key",r)
            first=page(root,{})
            self.assertEqual((first["total"],first["next_offset"]),(19,15))
            record_decision(root,"key",dict(r,at=25,action="wait"))
            tail=page(root,dict(offset=15,snapshot=first["snapshot"]))
            self.assertEqual([x["at"] for x in tail["items"]],[3,2,1,0])
            self.assertIsNone(tail["next_offset"])
            current=page(root,{})
            self.assertEqual(current["total"],20)
            self.assertIn("esperar",current["items"][0]["detail"])
            self.assertNotIn("key",str(current))
    def test_unavailable_historical_stream_and_invalid_params(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            self.assertEqual(page(root,dict(kind="changes"),root)["items"],[])
            for bad in ({"offset":False},{"snapshot":-1},{"kind":"sql"}):
                with self.assertRaises(Denied):page(root,bad,root)
