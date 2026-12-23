from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import release_host as host
from scripts import release_recovery as recovery
from scripts.release_transition import event


class InterruptedRelease(unittest.TestCase):
    def setUp(self):
        self.scratch=tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root=Path(self.scratch.name)
        self.data=self.root/"data/qunbit-v02"
        self.data.mkdir(parents=True)
        self.folder=self.root/"rollback77"
        self.folder.mkdir()
        self.meta={"versionCode":77,"versionName":"v77","size":123,"sha256":"a"*64}
        self.revision="d"*40

    def db(self, path, amount):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS ledger(amount)")
            db.execute("DELETE FROM ledger")
            db.execute("INSERT INTO ledger VALUES(?)",(amount,))

    def amount(self, path):
        with closing(sqlite3.connect(path)) as db:
            return db.execute("SELECT amount FROM ledger").fetchone()[0]

    def test_intent_survives_exit_before_or_after_remote_publication(self):
        old={"versionCode":76,"sha256":"b"*64}
        self.assertIsNone(recovery.unconfirmed(self.root,old))
        recovery.intent(self.root,self.meta,self.revision)
        recovery.intent(self.root,self.meta,self.revision)
        self.assertEqual(recovery.unconfirmed(self.root,old),{"meta":self.meta,"revision":self.revision})
        self.assertIsNone(recovery.unconfirmed(self.root,{"versionCode":78}))
        self.assertIsNotNone(recovery.unconfirmed(self.root,self.meta))
        event(self.root,self.meta,"publication","full_download_verified",{"trigger":"recovery_public_download"})
        self.assertIsNone(recovery.unconfirmed(self.root,old))
        self.assertIsNone(recovery.unconfirmed(self.root,self.meta))

    def test_partial_db_copy_cannot_mix_epochs_after_old_engine_resumes(self):
        a,b=self.data/"a.sqlite3",self.data/"b.sqlite3"
        self.db(a,1);self.db(b,1)
        real_connect=sqlite3.connect
        def interrupted(name,*args,**kw):
            if isinstance(name,str) and name==b.resolve().as_uri()+"?mode=ro":
                raise sqlite3.OperationalError("interrupted")
            return real_connect(name,*args,**kw)
        with patch.object(host.sqlite3,"connect",side_effect=interrupted):
            with self.assertRaises(sqlite3.OperationalError):
                host.backup_databases(self.root,self.folder)
        self.assertFalse((self.folder/"databases.json").exists())
        self.db(a,2);self.db(b,2)
        host.backup_databases(self.root,self.folder)
        self.assertEqual([self.amount(self.folder/"databases"/p.name) for p in (a,b)],[2,2])
        (self.folder/"databases.json").unlink()
        self.assertEqual(host.backup_databases(self.root,self.folder),2)
        self.assertTrue((self.folder/"databases.json").is_file())

    def state(self,contents,names=("backend/a.py","backend/b.py")):
        data={}
        saved={}
        for name,current in zip(names,contents):
            path=self.root/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(current)
            dst=self.folder/"files"/name
            dst.parent.mkdir(parents=True,exist_ok=True)
            dst.write_bytes(b"old")
            data[name]=(current,b"new")
            saved[name]=hashlib.sha256(b"old").hexdigest()
        (self.folder/"host-plan.json").write_text(json.dumps({"from":"c"*40,"to":self.revision,"files":saved}))
        self.db(self.data/"ledger.sqlite3",2)
        return data

    def activate(self,files):
        @contextmanager
        def acquire(*a):
            yield SimpleNamespace(acquired=True,operation_id="own")
        fence=SimpleNamespace(specialized_operation=acquire)
        configs=[{},{"mode":"paper","release_version":"v77"}]
        with patch.dict(sys.modules,{"scripts.specialized_maintenance":fence}),patch.object(host,"install_plan",return_value=(self.folder,files)),patch.object(host,"config",side_effect=configs),patch.object(host,"active_port",return_value=False),patch.object(host,"capture_before"),patch.object(host,"start") as launch:
            result=host.activate(self.root,self.meta,self.root,"c"*40,self.revision,"v76")
        self.assertEqual(launch.call_count,1)
        return result

    def started(self):
        event(self.root,self.meta,"server","activation_started",{"backup":self.folder.name,"previous":"v76"})

    def test_resume_after_close_and_before_first_database_copy(self):
        files=self.state((b"old",b"old"))
        with self.assertRaisesRegex(RuntimeError,"servidor anterior"):
            self.activate(files)
        self.started()
        self.assertEqual(self.activate(files),"updated")
        self.assertTrue((self.folder/"databases"/".generation.json").is_file())
        self.assertEqual([ (self.root/n).read_bytes() for n in files ],[b"new",b"new"])

    def test_error_on_second_invocation_rolls_back_both_invocations(self):
        files=self.state((b"new",b"old"))
        self.started()
        host.backup_databases(self.root,self.folder)
        real_put=host.put
        def fail_second(path,body):
            if path==self.root/"backend/b.py" and body==b"new":
                raise OSError("failure in second attempt")
            return real_put(path,body)
        with patch.object(host,"put",side_effect=fail_second):
            with self.assertRaisesRegex(OSError,"second attempt"):
                self.activate(files)
        self.assertEqual([ (self.root/n).read_bytes() for n in files ],[b"old",b"old"])

    def test_prearmed_recovery_is_the_only_allowed_change_without_db_seal(self):
        files=self.state((b"new",b"old"),("scripts/health_interval.py","backend/b.py"))
        self.started()
        with self.assertRaisesRegex(RuntimeError,"previos al sellado"):
            self.activate(files)
        (self.folder/"bootstrap-plan.json").write_text(json.dumps({
            "revision":self.revision,"files":{"scripts/health_interval.py":hashlib.sha256(b"new").hexdigest()}}))
        self.assertEqual(self.activate(files),"updated")
        self.assertEqual(set(host.changed_runtime_files(self.root,self.folder,files,self.revision)),{"backend/b.py"})
        self.assertEqual((self.folder/"files/scripts/health_interval.py").read_bytes(),b"old")
