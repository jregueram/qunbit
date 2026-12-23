import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from backend.compute_team import snapshot
from backend.cooperative_compute import POOL,KIND,android_id,queue
from backend.pool_resources import DIRECTION

class TeamCapacity(unittest.TestCase):
    def test_exact_receipts_contact_and_anonymous_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp);now=100000.0
            owner="fixture";device="mobile-1";android=android_id(owner,device)
            with closing(queue.connect(directory)) as db,db:
                rows=[
                    ("a",POOL,KIND,"completed",now-30,"hp",{"count":32}),
                    ("b",POOL,DIRECTION,"completed",now-15,android,{"direction":"UP"}),
                    ("c",POOL,KIND,"completed",now-600,android,{"count":16}),
                    ("d",POOL,KIND,"completed",now-10,"retired-volunteer",{"count":4}),
                    ("e","private",KIND,"completed",now-1,"hp",{"count":99}),
                    ("f",POOL,KIND,"failed",now-1,"hp",{"count":99}),
                    ("g",POOL,KIND,"completed",now+1,"hp",{"count":99}),
                    ("h",POOL,KIND,"completed",now-86401,"hp",{"count":99}),
                ]
                for ident,scope,kind,state,finished,worker,result in rows:
                    db.execute("""INSERT INTO jobs(id,owner,kind,priority,payload,state,created,expires,worker,result,finished)
                        VALUES(?,?,?,10,'{}',?,?,?,?,?,?)""",
                        (ident,scope,kind,state,finished-10,finished+60,worker,json.dumps(result),finished))
                db.execute("""INSERT INTO jobs(id,owner,kind,priority,payload,state,created,expires,worker,lease_until)
                    VALUES('i',?,?,10,'{}','running',?,?,'volunteer-example',?)""",(POOL,KIND,now-10,now+30,now+10))
            with closing(sqlite3.connect(directory/"volunteer-installations.sqlite3")) as db,db:
                db.execute("CREATE TABLE devices(credential TEXT,device TEXT,family TEXT,cores TEXT)")
                db.execute("INSERT INTO devices VALUES('private-fixture','example','iphone','5-8')")
                db.execute("CREATE TABLE volunteer_contacts(worker TEXT,seen REAL)")
                db.execute("INSERT INTO volunteer_contacts VALUES('volunteer-example',?)",(now-10,))
            report={"devices":[{"device":"server","name":"HP","last_seen":now,"ms":2000},
                     {"device":device,"name":"Android","last_seen":now-8,"ms":1000}],"measured_ms":3000}
            data=snapshot(directory,owner,report,now)
            self.assertEqual(data["registered_devices"],3)
            self.assertEqual(data["recent_devices"],3)
            self.assertEqual(data["public_contributing_devices"],2)
            self.assertEqual(data["unattributed_workers_5m"],1)
            self.assertEqual(data["totals_5m"],dict(numerical=2,forecasts=1,returns=36,tasks=3))
            self.assertEqual(data["totals_24h"]["tasks"],4)
            self.assertEqual(data["active_tasks"],1)
            self.assertEqual(data["measured_review_s"],3)
            self.assertEqual(data["numerical_per_min"],.4)
            self.assertNotIn("private-fixture",json.dumps(data))
            self.assertTrue(all(data["sources"].values()))

    def test_absent_sources_and_old_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            data=snapshot(Path(tmp),"fixture",{"devices":[]},100000)
            self.assertEqual(data["registered_devices"],0)
            self.assertEqual(data["totals_5m"]["tasks"],0)
