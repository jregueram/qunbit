import json,os,runpy,tempfile,unittest
from pathlib import Path
from unittest.mock import patch,Mock
from infrastructure.tailscale import launch
from infrastructure.render import launch as legacy
from scripts import publish_android

ORIGIN="https://owner.example-tailnet.ts.net"
class TailnetOwner(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.profile=self.root/".tools/qunbit-tailnet"
        (self.profile/"android").mkdir(parents=True)
        self.meta={"versionCode":84,"versionName":"2.0.0-beta.33"}
        self.new={"versionCode":85,"versionName":"2.0.0-beta.34"}
        self.plan={"channel":"tailnet","origin":ORIGIN,"apk":self.new,"previous":self.meta}
        self.approve(self.plan,self.meta)
    def approve(self,plan,meta):
        (self.root/".tools/approved-android.json").write_text(json.dumps(plan))
        (self.profile/"android/latest.json").write_text(json.dumps(meta))
    def test_owner_identity_survives_offline_and_publication_transition(self):
        self.assertEqual(launch.owner_profile(self.root,ORIGIN),self.profile)
        self.approve(self.plan,self.new)
        self.assertEqual(launch.owner_profile(self.root,ORIGIN),self.profile)
        self.assertIsNone(launch.owner_profile(self.root,"https://other.example.ts.net"))
        self.approve(self.plan,{"versionCode":86})
        self.assertIsNone(launch.owner_profile(self.root,ORIGIN))
        self.approve(dict(self.plan,channel="render"),self.meta)
        self.assertIsNone(launch.owner_profile(self.root,ORIGIN))
    def test_healthy_gateway_no_duplicate_spawn(self):
        with patch.object(launch,"gateway_ready",return_value=True),patch("backend.process_lifecycle.spawn") as spawn:
            self.assertTrue(launch.start_if_configured(self.root,ORIGIN))
            spawn.assert_not_called()
    def test_render_start_and_publish_are_disabled_for_tailnet(self):
        with patch.object(legacy,"ROOT",self.root),patch.object(legacy,"spawn") as spawn:
            self.assertFalse(legacy.start_if_configured())
            spawn.assert_not_called()
        with patch.object(publish_android,"ROOT",self.root):
            with self.assertRaisesRegex(RuntimeError,"private Tailnet"):publish_android.publish()
    def test_owner_does_not_depend_on_stale_render_override(self):
        q=runpy.run_path(str(Path(__file__).resolve().parents[1]/"Qunbit.pyw"))
        run=q["run"]; g=run.__globals__
        (self.root/"config").mkdir()
        (self.root/"config/public-origin.txt").write_text(ORIGIN)
        local,gateway,panel=Mock(),Mock(return_value=True),Mock()
        with patch.dict(g,{"ROOT":self.root,"start_local_services":local,"start_if_configured":gateway,
                           "open_panel":panel,"shutdown":Mock()}),patch.dict(os.environ,{"QUNBIT_PUBLIC_ORIGIN":"https://legacy.onrender.com"}):
            run(["--abrir-panel"])
        local.assert_called_once_with()
        gateway.assert_called_once_with(self.root,ORIGIN)
        self.assertTrue(panel.call_args.kwargs["local"])
        self.assertEqual(panel.call_args.kwargs["relay"],ORIGIN)
    def test_remote_client_cannot_become_owner(self):
        q=runpy.run_path(str(Path(__file__).resolve().parents[1]/"Qunbit.pyw"))
        run=q["run"];g=run.__globals__
        (self.root/"config").mkdir()
        (self.root/"config/public-origin.txt").write_text(ORIGIN)
        (self.root/".tools/approved-android.json").unlink()
        local,panel=Mock(),Mock()
        with patch.dict(g,{"ROOT":self.root,"start_local_services":local,"open_panel":panel,"shutdown":Mock()}),patch.dict(os.environ,{"QUNBIT_PUBLIC_ORIGIN":ORIGIN}):
            run(["--abrir-panel"])
        local.assert_not_called()
        self.assertFalse(panel.call_args.kwargs["local"])
        self.assertEqual(panel.call_args.args[0],ORIGIN)
