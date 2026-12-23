import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from scripts import tailnet_release as t

class PrivateRelease(unittest.TestCase):
    def plan(self,origin="https://host.example.ts.net"):
        return {"channel":"tailnet","origin":origin}
    def test_exact_origin(self):
        self.assertEqual(t.origin_for(self.plan()),"https://host.example.ts.net")
        for value in ("http://host.ts.net","https://host.ts.net.evil.example",
                      "https://host.ts.net/path","https://host.ts.net:443",
                      "https://other@host.ts.net","https://host.ts.net?x=1"):
            with self.subTest(value=value),self.assertRaises(ValueError):
                t.origin_for(self.plan(value))
    def test_reject_unconnected_config(self):
        with patch.object(t,"fetch",return_value=b'{"mode":"paper","engine_connected":false}'):
            with self.assertRaises(ValueError):t.private_config(t.origin_for(self.plan()))
    def test_manifest_mismatch_never_verifies(self):
        with patch.object(t,"fetch",return_value=b'{"versionCode":83}'),patch.object(t,"full_download") as download:
            self.assertFalse(t.verified_online(self.plan(),{"versionCode":84}))
            download.assert_not_called()
    def test_private_full_download_required(self):
        m={"versionCode":84}
        with patch.object(t,"fetch",return_value=json.dumps(m).encode()),patch.object(t,"full_download",side_effect=ValueError("bad hash")) as download:
            self.assertFalse(t.verified_online(self.plan(),m))
            download.assert_called_once_with(t.origin_for(self.plan()),m)
    def test_legacy_signed_predecessor(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); (root/".tools").mkdir()
            (root/".tools/approved-android.json").write_text(json.dumps(self.plan()))
            apk=root/"app.apk"
            with patch.object(t.android_release,"describe",side_effect=[ValueError("origin"),{"versionCode":83}]) as check:
                self.assertEqual(t.describe_delivery(root,apk)["versionCode"],83)
                self.assertEqual(check.call_args_list[-1].args,(apk,t.LEGACY))
    def test_refused_lock_has_no_writes(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        @contextmanager
        def deny(*a,**kw):yield SimpleNamespace(acquired=False,reason="another_run_active")
        with patch.object(t,"specialized_operation",deny),patch.object(t,"verify_candidate") as check:
            self.assertEqual(t.publish(Path("unused")),{"deferred":"another_run_active"})
            check.assert_not_called()
