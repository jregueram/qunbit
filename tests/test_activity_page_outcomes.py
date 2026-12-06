import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agents.opportunity_routing import sealed
from backend.qwen_activity import activity


class ActivityOutcomePage(unittest.TestCase):
    def test_lifecycle_on_real_paginated_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            key="auto-repeated"
            d=dict(side="buy",market="mexc:JELLYJELLYUSDT",quantity="1",evidence={"route":"extended"})
            def append(db,n,at):
                digest=f"{n:064x}"
                pending=dict(d,action="pending",at=at,pretrade_required={"request_id":key,"digest":digest})
                db.execute("INSERT INTO decision_history VALUES(?,?,?)",(key,at,json.dumps(pending)))
                role=dict(role=2,cycle="sample",summary="Dato de prueba",fingerprint="e"*64)
                part=dict(model="gemma4:12b",kind="reasoning",roles=[2],observations=[role])
                record=sealed(dict(policy="hp-specialists-on-demand-v1",participants=[part],observed=1,request_id=key,proposal_hash=digest))
                final=dict(d,at=at,action="pass",pretrade_consensus=dict(
                    seq=n,request_id=key,proposal_hash=digest,expires=at+5,
                    hp_opinion="PASS",status="timely",policy="hp-specialists-on-demand-v1",routing_evidence=record))
                db.execute("INSERT INTO decision_history VALUES(?,?,?)",(key,at,json.dumps(final)))
                return final
            with closing(sqlite3.connect(root/"qwen-final.sqlite3")) as db, db:
                db.execute("CREATE TABLE decision_history(id,at,body)")
                append(db,1,10)
                rejected=append(db,3,20)
            with closing(sqlite3.connect(root/"universe-strategy.sqlite3")) as db, db:
                db.execute("CREATE TABLE attempts(id,status,receipt)")
                db.execute("INSERT INTO attempts VALUES(?,'rejected',?)",(key,json.dumps(dict(qwen_final=rejected, execution_rejection=dict(at=22,reason="Precio rechazado.")))))
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as db, db:
                db.execute("CREATE TABLE market_fills(request_id,market_key,side,gross,fee,at,origin,receipt)")
            with closing(sqlite3.connect(root/"autonomous-optimizer.sqlite3")) as db, db:
                db.execute("CREATE TABLE cycles(started,finished,report,error)")
                db.executemany("INSERT INTO cycles VALUES(?,?,NULL,NULL)",[(100+i,101+i) for i in range(20)])
            first=activity(root,{},root)
            self.assertFalse(any(v["kind"]=="decisions" for v in first["items"]))
            older=activity(root,{"before":first["next"]},root)
            cards={v["id"]:v for v in older["items"]}
            for n in (1,2):
                self.assertEqual(cards[f"decisions-{n}"]["execution_outcome"]["state"],"expired")
            for n in (3,4):
                card=cards[f"decisions-{n}"]
                self.assertEqual(card["execution_outcome"]["state"],"rejected")
                self.assertIn("Precio rechazado.",card["summary"])
                self.assertNotIn("todavía",card["summary"])
                self.assertNotIn("voto",card["detail"])
                self.assertEqual(card["routing_evidence"]["participants"][0]["model"],"gemma4:12b")
            self.assertIn("gemma4:12b aportó evidencia",cards["decisions-4"]["detail"])
            with closing(sqlite3.connect(root/"paper_v2.sqlite3")) as db, db:
                db.execute("INSERT INTO market_fills VALUES(?,?,'buy',990,5,21,'automatic',?)",
                    (key,"mexc:JELLYJELLYUSDT",json.dumps({"committee":{"qwen_final":rejected}})))
            again=activity(root,{"before":first["next"]},root)
            card=next(v for v in again["items"] if v["id"]=="decisions-4")
            self.assertEqual(card["execution_outcome"]["receipt_id"],"market-1")
            self.assertIn("registró la operación",card["summary"])


if __name__ == "__main__":
    unittest.main()
