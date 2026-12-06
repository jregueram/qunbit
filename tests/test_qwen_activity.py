from contextlib import closing
import sqlite3
import json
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

    def test_recent_executions_are_newest_first_even_after_many_analyses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as db, db:
                db.execute("CREATE TABLE fills(at,asset,side,gross,fee)")
                for at in (4, 8, 1, 7, 5, 3):
                    db.execute("INSERT INTO fills VALUES(?, 'BTC', 'buy', 100, 1)", (at,))
            page = activity(root, {}, root)
            self.assertEqual([x["at"] for x in page["latest_trades"]], [8, 7, 5, 4, 3])
            self.assertEqual(page["latest_trade"], page["latest_trades"][0])

    def test_core_and_extended_fills_explain_their_own_pretrade_authorization(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = dict(market="BTC", side="buy", action="pass", reason="El precio y el importe seguían dentro del límite.",
                          physical=[{"provider": "Belenos"}],
                          pretrade_consensus=dict(seq=31, status="timely", hp_vote="WAIT", hp_opinion="PASS", finished=48,
                              votes=[dict(name="Redmi", opinion="PASS", received=42),
                                     dict(name="Tablet", opinion="WAIT", received=43)]))
            with closing(sqlite3.connect(root/"qwen-final.sqlite3")) as db, db:
                db.execute("CREATE TABLE decisions(id,at,body)")
                db.execute("INSERT INTO decisions VALUES(?,?,?)", ("core/BTC/8/buy",50,json.dumps(policy)))
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as db, db:
                db.execute("CREATE TABLE fills(cycle,at,asset,side,gross,fee)")
                db.execute("INSERT INTO fills VALUES(8,50,'BTC','buy',1000,10)")
                db.execute("CREATE TABLE market_fills(at,market_key,side,gross,fee,origin,receipt)")
                db.execute("INSERT INTO market_fills VALUES(51,'gate:BTC_USDT','buy',1000,10,'automatic',?)",
                           (json.dumps({"committee":{"qwen_final":policy}}),))
            fills=activity(root,{},root)["latest_trades"]
            self.assertEqual(len(fills),2)
            self.assertEqual(fills[0]["detail"],fills[1]["detail"])
            for component in ("Redmi votó por seguir","Tablet votó por esperar","el HP votó por esperar","el HP autorizó",
                              policy["reason"],"10,10 CHF","medición de Belenos"):
                self.assertIn(component,fills[0]["detail"])

    def test_advisory_consensus_remains_distinct_from_an_authorized_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with closing(sqlite3.connect(root/"qwen-final.sqlite3")) as db,db:
                db.execute("CREATE TABLE decision_history(id,at,body)")
                db.execute("CREATE TABLE peer_consensus(seq INTEGER PRIMARY KEY,started,finished,opinions,state,hp_opinion)")
                for seq,extra in ((1,{}),(2,{"pretrade_required": {"request_id":"r"}})):
                    body=dict(action="pending",market="BTC",side="sell",**extra)
                    db.execute("INSERT INTO decision_history VALUES(?,?,?)",(str(seq),seq,json.dumps(body)))
                    db.execute("INSERT INTO peer_consensus VALUES(?,?,?,?,'timely','WAIT')",
                               (seq,seq+5,seq+10,json.dumps([dict(opinion="WAIT")])))
            messages={row["id"]:row["detail"] for row in activity(root,{},root)["items"]}
            self.assertIn("en pruebas",messages["consensus-1"])
            self.assertIn("autorización previa",messages["consensus-2"])
            self.assertIn("esperando los análisis",messages["decisions-2"])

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

