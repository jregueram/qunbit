"""Production periodic refresh never fabricates a model receipt or discards history."""
from contextlib import closing
from datetime import datetime,timezone
import json,sqlite3,time
from pathlib import Path
from tempfile import TemporaryDirectory
from agents import role_advisory as a

def test_periodic_rotation_and_freshness():
    with TemporaryDirectory() as tmp:
        root=Path(tmp); now=time.time()
        at=datetime.fromtimestamp(now-7200,timezone.utc).isoformat()
        with closing(sqlite3.connect(root/"agents.sqlite3")) as db,db:
            db.executescript("CREATE TABLE roles(id PRIMARY KEY,suspended); CREATE TABLE reviews(role,output,cycle); CREATE TABLE cycles(seq,cycle,at)")
            db.execute("INSERT INTO cycles VALUES(1,'100',?)",(at,))
            for r in range(1,41):
                db.execute("INSERT INTO roles VALUES(?,0)",(r,))
                db.execute("INSERT INTO reviews VALUES(?,?,'100')",(r,json.dumps({"status":"funcional","source":"fixture","metrics":{},"data_at":at})))
        assert a.snapshot(root,now-7200)=="100"
        with closing(a.connect(root)) as db,db:
            db.execute("UPDATE role_receipts SET state='completed',finished=?,actual_model=requested_model,grounding='supported',check_version=?",(now-7190,a.VERSION))
        assert not a.status(root)["roles"][1]["receipt_fresh"]
        with closing(sqlite3.connect(root/"agents.sqlite3")) as db,db:
            db.execute("INSERT INTO cycles VALUES(2,'200',?)",(datetime.fromtimestamp(now,timezone.utc).isoformat(),))
            db.execute("INSERT INTO reviews SELECT role,output,'200' FROM reviews WHERE cycle='100'")
            db.execute("UPDATE roles SET suspended=1 WHERE id=40")
        assert a.snapshot(root,now)=="100"
        (root/"role-refresh-policy.json").write_text(json.dumps({"enabled":True,"interval_s":1800}))
        assert a.snapshot(root,now)=="200"
        with closing(a.connect(root)) as db:
            assert db.execute("SELECT count(*) FROM role_receipts WHERE cycle='200' AND state='pending'").fetchone()[0]==39
            assert db.execute("SELECT purpose FROM cohorts WHERE cycle='200'").fetchone()[0]=="refresh"
            assert db.execute("SELECT count(*) FROM role_receipts WHERE cycle='100' AND state='completed'").fetchone()[0]==40
        assert a.snapshot(root,now+1)=="200"
