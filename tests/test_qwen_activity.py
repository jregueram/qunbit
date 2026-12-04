from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from backend.qwen_activity import activity
from backend.identity import Denied


class ActivityFeed(unittest.TestCase):
    def test_latest_fill_remains_available_after_twenty_newer_reviews(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as db,db:
                db.execute("CREATE TABLE fills(at,asset,side,gross,fee)")
                db.execute("INSERT INTO fills VALUES(50,'BTC','buy',1000,10)")
            with closing(sqlite3.connect(root/"autonomous-optimizer.sqlite3")) as db,db:
                db.execute("CREATE TABLE cycles(started,finished,report,error)")
                db.executemany("INSERT INTO cycles VALUES(?,?,NULL,NULL)",[(at,at+1) for at in range(60,80)])
            first=activity(root,{},root)
            self.assertEqual(len(first["items"]),15)
            self.assertTrue(all(i["kind"]=="optimizer" for i in first["items"]))
            trade=first["latest_trade"]
            self.assertEqual(trade["id"],"wallet-1")
            tail=activity(root,{"before":first["next"]},root)
            self.assertEqual(tail["items"].count(trade),1)
            self.assertNotIn("latest_trade",tail)

    def test_orders_and_audits_share_stable_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as db, db:
                db.execute("CREATE TABLE fills(at,asset,side,gross,fee)")
                db.executemany("INSERT INTO fills VALUES(50,'BTC','buy',1000,10)",[()]*16)
                db.execute("CREATE TABLE market_fills(at,market_key,side,gross,fee,origin,receipt)")
                db.execute("INSERT INTO market_fills VALUES(50,'gate:UAI_USDT','sell',1500,10,'automatic',NULL)")
            first=activity(root,{},root)
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as db, db:
                db.execute("INSERT INTO fills VALUES(51,'ETH','buy',2000,10)")
            second=activity(root,{"before":first["next"]},root)
            all_items=first["items"]+second["items"]
            self.assertEqual(len(set(x["id"] for x in all_items)),17)
            sale=next(x for x in all_items if x["kind"]=="market")
            self.assertIn("Venta paper ejecutada",sale["title"])
            self.assertIn("14,90 CHF",sale["detail"])
            self.assertIn("10,10 CHF",first["items"][0]["detail"])
            self.assertIsNone(second["next"])
            with self.assertRaises(Denied):
                activity(root,{"before":[50,[],1]},root)

