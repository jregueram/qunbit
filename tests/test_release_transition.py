import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import release_host as host
from scripts import release_transition as transition
from scripts import tablet_delivery as delivery


class ReleaseTransition(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Independent synthetic root must not inherit the real publisher delegation.
        import os
        from scripts.specialized_maintenance import detached_env
        self.enterContext(patch.dict(os.environ, detached_env(), clear=True))
        self.root=Path(self.tmp.name)
        self.meta=dict(versionCode=77,versionName="test.77",sha256=hashlib.sha256(b"signed").hexdigest(),size=6)
        self.data=self.root/"data/qunbit-v02";self.data.mkdir(parents=True)
        self.apk=self.root/"signed.apk";self.apk.write_bytes(b"signed")

    def read_events(self):
        with closing(sqlite3.connect(self.data/"delivery-history/transitions.sqlite3")) as db:
            return [(t,p,json.loads(b)) for t,p,b in db.execute("SELECT target,phase,evidence FROM events ORDER BY id")]

    def test_cutovers_captured_before_and_after_and_unchanged_retry(self):
        past={"desktop":{"sha256":"1"*64},"server":{"sha256":"2"*64,"version":"test.76","health":"ok"}}
        new={"desktop":{"sha256":"3"*64},"server":{"sha256":"4"*64,"version":"test.77","health":"ok"}}
        with patch.object(transition,"snapshot",side_effect=[past,new,new,new]):
            transition.capture_before(self.root,self.meta)
            transition.capture_before(self.root,self.meta)
            audited={"desktop":{"state":"files_verified"},"server":{"state":"healthy"}}
            transition.record_host_verified(self.root,self.meta,audited)
            transition.record_host_verified(self.root,self.meta,audited)
        seen=self.read_events()
        self.assertEqual(len(seen),4)
        self.assertEqual(seen[0],("desktop","before",past["desktop"]))
        self.assertEqual(seen[1],("server","before",past["server"]))
        self.assertEqual(seen[-1][2]["version"],"test.77")
        self.assertEqual(seen[-1][2]["sha256"],"4"*64)

    def test_completion_requires_own_publication_and_both_authenticated_reports(self):
        self.assertFalse(delivery.pending(self.root))
        delivery.record_release(self.root,self.meta,self.apk)
        self.assertFalse(delivery.pending(self.root))
        (self.root/".tools").mkdir(exist_ok=True)
        for name in ("tablet","redmi"):(self.root/f".tools/qunbit-{name}-serial.txt").write_text(name)
        transition.event(self.root,self.meta,"publication","full_download_verified",{"test":True})
        self.assertTrue(delivery.pending(self.root))
        for target,phase in (("desktop","verified"),("server","verified"),("tablet","signed_package_verified"),
                             ("tablet","app_reported"),("redmi","signed_package_verified")):
            transition.event(self.root,self.meta,target,phase,{})
        self.assertTrue(delivery.pending(self.root))
        transition.event(self.root,self.meta,"redmi","app_reported",{})
        self.assertFalse(delivery.pending(self.root))

    def test_post_publish_dispatches_in_same_call_and_retry_can_recover(self):
        order=[]
        def record(*a):
            order.append("record")
            delivery.record_release_original(*a)
        with patch.object(delivery,"record_release_original",delivery.record_release,create=True),patch.object(delivery,"record_release",side_effect=record),patch.object(delivery,"retry",side_effect=lambda r:order.append("devices") or {"redmi":{"state":"waiting_usb"}}),patch.object(host,"activate",side_effect=lambda *a:order.append("activate") or "waiting_safe_window"),patch.object(delivery,"audit_host",side_effect=lambda r:order.append("audit") or {}),patch.object(transition,"snapshot",return_value={}):
            res=delivery.after_publish(self.root,self.meta,self.apk,source=self.root,previous="old",revision="new",previous_name="test.76")
        self.assertEqual(order,["record","devices","activate","audit"])
        self.assertEqual(res["android"]["redmi"]["state"],"waiting_usb")
        self.assertEqual([t[1] for t in self.read_events()],["full_download_verified","pending_safe_window"])
        self.assertTrue(delivery.pending(self.root))

    def test_process_only_does_not_prove_current_authenticated_android(self):
        t=time.time()
        def adb(root,*args,timeout):
            import hmac
            if "pidof" in args:return "234"
            if "qunbit-usb-proof" in args:
                return "QUNBIT_USB_PROOF="+hmac.new(physical[0],("Qunbit USB health v1:"+args[-1]).encode(),hashlib.sha256).hexdigest()
            return ""
        physical=[b"d"]
        dbp=self.data/"qwen-devices.sqlite3"
        with closing(sqlite3.connect(dbp)) as db,db:
            db.execute("create table android_versions(owner,device,code,version,reported)")
            db.execute("create table devices(owner,device,model,last_seen)")
            db.execute("insert into devices values ('a','d','Xiaomi ABC',?)",(t,))
            db.execute("insert into android_versions values ('a','d',76,'test.76',?)",(t,))
        stale=transition.android_health(self.root,self.meta,"s",t,adb)
        self.assertTrue(stale["process_running"]);self.assertFalse(stale["authenticated_report"])
        with closing(sqlite3.connect(dbp)) as db,db:
            db.execute("insert into android_versions values ('a','d',77,'test.77',?)",(t,))
        self.assertTrue(transition.android_health(self.root,self.meta,"s",t,adb)["authenticated_report"])
        with closing(sqlite3.connect(dbp)) as db,db:
            db.execute("insert into devices values ('a','d2','Xiaomi ABC',?)",(t,))
        physical[0]=b"d2"
        self.assertFalse(transition.android_health(self.root,self.meta,"s",t,adb)["authenticated_report"])

    def test_manual_notice_is_durable_and_does_not_repeat(self):
        with patch.object(subprocess,"Popen") as launch:
            transition.notice(self.root,self.meta,"redmi","usb_authorization_required")
            transition.notice(self.root,self.meta,"redmi","pending_android_confirmation")
        self.assertLessEqual(launch.call_count,1)
        self.assertEqual([x[1] for x in self.read_events()],["manual_notice"])
        files=list((self.data/"delivery-history").glob("*-notice.json"))
        self.assertEqual(len(files),1)
        self.assertEqual(json.loads(files[0].read_bytes())["reason"],"usb_authorization_required")

    def test_real_temporary_git_tree_refuses_drift_and_restores_original(self):
        stage=self.root/"src";stage.mkdir()
        def git(*args):
            return subprocess.check_output(["git","-C",stage,*args]).decode().strip()
        git("init","--quiet");git("config","user.email","tests@invalid.example");git("config","user.name","Release test")
        name="backend/test_release_module.py"
        for folder in (self.root,stage):
            (folder/name).parent.mkdir();(folder/name).write_text("v1\n")
        git("add",".");git("commit","--quiet","-m","base");one=git("rev-parse","HEAD")
        (stage/name).write_text("v2\n");git("add",".");git("commit","--quiet","-m","next");two=git("rev-parse","HEAD")
        (self.root/name).write_text("independent\n")
        with self.assertRaisesRegex(ValueError,"Cambio local independiente"):host.install_plan(self.root,stage,one,two,self.meta)
        (self.root/name).write_text("v1\n")
        directory,files=host.install_plan(self.root,stage,one,two,self.meta)
        self.assertEqual(files[name][1],(stage/name).read_bytes())
        (self.root/name).write_text("v2\n")
        host.restore_files(self.root,directory)
        self.assertEqual((self.root/name).read_text(),"v1\n")
        with closing(sqlite3.connect(self.data/"paper.sqlite3")) as db,db:
            db.execute("create table ledger(amount)");db.execute("insert into ledger values (17)")
        self.assertEqual(host.backup_databases(self.root,directory),1)
        with closing(sqlite3.connect(directory/"databases/paper.sqlite3")) as db:
            self.assertEqual(db.execute("select amount from ledger").fetchone()[0],17)

    def test_unconfirmed_push_does_not_mark_online_when_previous_is_served(self):
        from scripts.release_recovery import intent
        from scripts import publish_android
        prior=dict(self.meta,versionCode=76,versionName="test.76",sha256=hashlib.sha256(b"previous").hexdigest(),size=8)
        pre=self.root/"prior.apk";pre.write_bytes(b"previous")
        delivery.record_release(self.root,prior,pre)
        stage=self.root/"source";(stage/"dist").mkdir(parents=True)
        (stage/"dist"/delivery.APK).write_bytes(self.apk.read_bytes())
        plan={"previous":prior,"apk":self.meta,"source":str(stage),"revision":"b"*40}
        (self.root/".tools").mkdir(exist_ok=True)
        (self.root/".tools/approved-android.json").write_text(json.dumps(plan))
        intent(self.root,self.meta,"b"*40)
        self.assertTrue(delivery.pending(self.root))
        with patch.object(publish_android,"verified_online",return_value=False):
            self.assertEqual(delivery.resume(self.root),{"pending":"public_download_unconfirmed"})
        self.assertEqual(json.loads((self.data/"verified-android-release.json").read_bytes()),prior)
        with patch.object(publish_android,"verified_online",return_value=True),patch.object(delivery,"describe",return_value=self.meta),patch.object(delivery,"retry",return_value={}),patch.object(delivery,"audit_host",return_value={}),patch.object(transition,"snapshot",return_value={}):
            delivery.resume(self.root)
        self.assertEqual(json.loads((self.data/"verified-android-release.json").read_bytes()),self.meta)
        seen=self.read_events()
        self.assertEqual(next(e[2]["trigger"] for e in seen if e[1]=="full_download_verified"),"recovery_public_download")

    def test_first_release_arms_the_existing_monitor_before_it_mutates_runtime(self):
        from scripts import release_bootstrap
        from scripts.release_bootstrap import arm
        folder=self.root/"rollback";folder.mkdir()
        files={"scripts/release_recovery.py":(None,b"recovery"),"scripts/health_interval.py":(None,b"monitor"),"backend/server.py":(None,b"runtime")}
        with patch.object(release_bootstrap,"install_plan",return_value=(folder,files)):
            arm(self.root,self.root,"a"*40,"b"*40,self.meta)
        saved=json.loads((folder/"bootstrap-plan.json").read_bytes())
        self.assertEqual(saved["revision"],"b"*40)
        self.assertEqual(saved["files"]["scripts/release_recovery.py"],hashlib.sha256(b"recovery").hexdigest())
        self.assertEqual((self.root/"scripts/health_interval.py").read_bytes(),b"monitor")
        self.assertFalse((self.root/"backend/server.py").exists())
