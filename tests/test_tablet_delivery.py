"""Delivery checks for the enrolled tablet; production package data is never removed."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts import tablet_delivery as delivery


class TabletDelivery(unittest.TestCase):
    def setUp(self):
        self.scratch=TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root=Path(self.scratch.name)
        self.meta={"versionCode":69,"versionName":"2.0.0-beta.18"}
        self.verify=Mock(return_value=self.meta)

    def run_sync(self, outputs):
        calls=Mock(side_effect=outputs)
        state=delivery.sync(self.root,"tablet",self.meta,calls,self.verify)
        return state,calls

    def test_offline_current_and_newer_never_install(self):
        for lines, expected in [
                (["someone_else\tdevice\n"],"waiting_usb"),
                (["tablet\tdevice","other"],"unexpected_device"),
                (["tablet\tdevice","pipa"," versionCode=69\n"],"installed"),
                (["tablet\tdevice","pipa"," versionCode=70\n"],"newer_installed")]:
            with self.subTest(expected=expected):
                self.assertEqual(self.run_sync(lines)[0]["state"],expected)
        self.verify.assert_not_called()

    def test_signed_update_preserves_data_and_only_restores_foreground(self):
        for active in [True,False]:
            with self.subTest(active=active):
                screen="mResumedActivity: ch.investai.terminal/.TerminalActivity" if active else "launcher"
                steps=["tablet\tdevice","pipa","versionCode=68",screen,"Success\n","versionCode=69"]
                if active:
                    steps.append("Started")
                state,calls=self.run_sync(steps)
                self.assertEqual(state,{"state":"installed","installed":69})
                commands=[c.args[3:] for c in calls.call_args_list]
                self.assertTrue(any(args[:2]==("install","-r") for args in commands))
                self.assertEqual(any("start" in args for args in commands),active)

    def test_refuses_wrong_signed_metadata(self):
        self.verify.return_value={"versionCode":68}
        with self.assertRaises(ValueError):
            self.run_sync(["tablet\tdevice","pipa","versionCode=67"])

    def test_public_receipt_only_after_exact_signed_bytes(self):
        import hashlib
        apk=self.root/"bundle.apk"
        apk.write_bytes(b"verified")
        self.meta.update(sha256=hashlib.sha256(b"verified").hexdigest(),size=8)
        delivery.record_release(self.root,self.meta,apk)
        receipt=self.root/"data/qunbit-v02/verified-android-release.json"
        self.assertEqual(json.loads(receipt.read_bytes()),self.meta)
        apk.write_bytes(b"different")
        with self.assertRaises(ValueError):
            delivery.record_release(self.root,dict(self.meta,versionCode=70),apk)
        self.assertEqual(json.loads(receipt.read_bytes()),self.meta)

    def test_both_enrollments_have_independent_identity_receipts_and_retries(self):
        # This temporary journal must acquire its own real test authority,
        # not inherit the unrelated production guard delegation.
        import os
        from scripts.specialized_maintenance import detached_env
        self.enterContext(patch.dict(os.environ, detached_env(), clear=True))
        data=self.root/"data/qunbit-v02"
        data.mkdir(parents=True)
        (data/"verified-android-release.json").write_text(json.dumps(self.meta))
        (self.root/".tools").mkdir()
        for dev in ("tablet","redmi"):
            (self.root/f".tools/qunbit-{dev}-serial.txt").write_text(dev)
        def fake(root,*args,timeout=30):
            if args==("devices",):
                return "tablet device\nredmi device"
            if args[:2]==("-s","tablet"):
                if "getprop" in args:
                    self.assertEqual(args[-1],"ro.product.device")
                    return "other"
                self.fail("Se consultó un dispositivo de identidad no coincidente")
            if "getprop" in args:
                self.assertEqual(args[-1],"ro.product.model")
                return "25028RN03Y"
            self.assertIn("dumpsys",args)
            return "versionCode=69"
        with patch.object(delivery,"adb",side_effect=fake), patch.object(delivery,"sync_verified",side_effect=lambda root,name,serial,meta,run,verify,**kw: delivery.sync(root,serial,meta,run,verify,**kw)):
            result=delivery.retry(self.root)
            self.assertEqual(result["redmi"]["state"],"installed")
            self.assertEqual(result["tablet"]["state"],"unexpected_device")
            (self.root/".tools/qunbit-tablet-serial.txt").write_text("!!!")
            self.assertEqual(delivery.retry(self.root)["redmi"]["installed"],69)
        self.assertEqual(json.loads((data/"verified-redmi-install.json").read_bytes())["installed"],69)
        self.assertEqual(json.loads((data/"verified-tablet-install.json").read_bytes())["state"],"retry")

    def test_audited_equal_version_confirms_signed_bytes_and_never_installs(self):
        meta=dict(self.meta,sha256="a"*64,size=99)
        def run(root,*args,timeout=30):
            if args==("devices",): return "tablet device"
            if "getprop" in args: return "pipa"
            if args[2:5]==("shell","dumpsys","package"):
                return "versionCode=69\nversionName=2.0.0-beta.18\nlastUpdateTime=2026-12-06 06:43:14"
            if "pm" in args: return "package:/data/app/base.apk"
            if "pull" in args: return "pulled"
            if "activities" in args: return "topResumedActivity ch.investai.terminal/.TerminalActivity"
            self.fail(str(args))
        verify=Mock(return_value=meta)
        result=delivery.sync_verified(self.root,"tablet","tablet",meta,run,verify,device_property="ro.product.device",expected="pipa")
        self.assertEqual(result["state"],"installed")
        record=json.loads(next((self.root/"data/qunbit-v02/delivery-history").glob("*.json")).read_bytes())
        self.assertEqual(record["effective"],meta)
        self.assertTrue(record["foreground"])
        self.assertNotIn("previous",record)
        self.assertNotIn("completed_at",record)
        self.assertEqual(verify.call_count,1)
        result=delivery.sync_verified(self.root,"tablet","tablet",meta,run,verify,device_property="ro.product.device",expected="pipa")
        self.assertEqual(result["state"],"installed")
        self.assertEqual(verify.call_count,1)

    def test_audited_equal_version_hash_mismatch_never_reinstalls(self):
        meta=dict(self.meta,sha256="a"*64,size=99)
        def run(root,*args,timeout=30):
            if args==("devices",): return "tablet device"
            if "getprop" in args: return "pipa"
            if args[2:5]==("shell","dumpsys","package"):
                return "versionCode=69\nversionName=2.0.0-beta.18\nlastUpdateTime=2026-12-06 06:43:14"
            if "pm" in args: return "package:/data/app/base.apk"
            if "pull" in args or "activities" in args: return ""
            self.fail(str(args))
        result=delivery.sync_verified(self.root,"tablet","tablet",meta,run,Mock(return_value=dict(meta,sha256="b"*64)),device_property="ro.product.device",expected="pipa")
        self.assertEqual(result["state"],"hash_mismatch")

    def test_audited_upgrade_records_before_and_after(self):
        meta=dict(self.meta,sha256="a"*64,size=99)
        before=dict(meta,versionCode=68,versionName="2.0.0-beta.17",sha256="b"*64)
        current=[before]
        installs=[]
        def run(root,*args,timeout=30):
            if args==("devices",): return "tablet device"
            if "getprop" in args: return "pipa"
            if args[2:5]==("shell","dumpsys","package"):
                return f"versionCode={current[0]['versionCode']}\nversionName={current[0]['versionName']}\nlastUpdateTime={current[0]['versionCode']}"
            if "pm" in args: return "package:/data/app/base.apk"
            if "pull" in args: return "pulled"
            if "activities" in args: return "launcher"
            if args[2:4]==("install","-r"):
                installs.append(args)
                record=json.loads(next((self.root/"data/qunbit-v02/delivery-history").glob("*.json")).read_bytes())
                self.assertEqual(record["previous"],before)
                current[0]=meta
                return "Success\n"
            self.fail(str(args))
        def verify(path,origin):
            return meta if path.name.startswith("Qunbit-") else current[0]
        for _ in range(2):
            result=delivery.sync_verified(self.root,"tablet","tablet",meta,run,verify,device_property="ro.product.device",expected="pipa")
            self.assertEqual(result["state"],"installed")
        record=json.loads(next((self.root/"data/qunbit-v02/delivery-history").glob("*.json")).read_bytes())
        self.assertEqual(record["previous"],before)
        self.assertEqual(record["effective"],meta)
        self.assertGreaterEqual(record["completed_at"],record["attempted_at"])
        self.assertEqual(len(installs),1)
