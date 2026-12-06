from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from backend import android_versions
from backend.identity import Denied

class AndroidPackageReceipts(unittest.TestCase):
    def test_owner_scoped_retries_and_versions(self):
        with TemporaryDirectory() as folder:
            d=Path(folder)
            body=dict(action="device_version_report",device_id="tablet",device_name="Tablet",package="ch.investai.terminal",versionCode=68,versionName="2.0.0-beta.17")
            self.assertEqual(android_versions.reports(d,"a"),[])
            for stamp in (10,15): self.assertTrue(android_versions.receive(d,"a",body,stamp)["accepted"])
            self.assertEqual(android_versions.reports(d,"a")[0]["reportedAt"],10)
            self.assertEqual(android_versions.reports(d,"b"),[])
            current=dict(body,versionCode=69,versionName="2.0.0-beta.18")
            android_versions.receive(d,"a",current,22)
            android_versions.receive(d,"a",body,19)
            self.assertEqual(android_versions.reports(d,"a")[0]["versionCode"],69)
            self.assertEqual(len(android_versions.reports(d,"a")),1)
            for field,value in (("versionCode",True),("package","other.app"),("device_id","../x"),("versionName",">HTML<"),("device_name","x\nxx")):
                with self.subTest(field=field), self.assertRaises(Denied):
                    android_versions.receive(d,"a",dict(current,**{field:value}),26)

    def test_signed_in_clients_receive_the_version_of_the_running_server(self):
        import secrets
        from werkzeug.test import Client
        from backend.identity import Accounts, Settings
        from backend.server import Application
        from agents.registry import Registry
        from paper_trading.v2_engine import Engine
        with TemporaryDirectory() as tmp:
            data=Path(tmp)
            settings=Settings("http://localhost")
            roles=Registry(data/"agents.sqlite3",quantum_profile="local_research")
            try:
                app=Application(settings,Accounts(data/"accounts.sqlite3",settings),Engine(data,roles),roles)
                client=Client(app)
                headers={"Origin":settings.origin}
                report={"action":"device_version_report","device_name":"Android","package":"ch.investai.terminal",
                        "versionCode":71,"versionName":"2.0.0-beta.20"}
                for device in ("xiaomi","redmi"):
                    self.assertEqual(client.post("/api/qwen",json=dict(report,device_id=device),headers=headers).status_code,401)
                self.assertEqual(client.post("/api/qwen",json={"action":"device_versions"},headers=headers).status_code,401)
                created=client.post("/api/register",json={"email":"android@example.test","password":secrets.token_urlsafe(32)},headers=headers)
                self.assertEqual(created.status_code,200)
                local=client.get("/api/config").json["ai_engine_version"]
                for device in ("xiaomi","redmi"):
                    result=client.post("/api/qwen",json=dict(report,device_id=device),headers=headers)
                    self.assertEqual(result.json,{"accepted":True,"ai_engine_version":local})
                state=client.post("/api/qwen",json={"action":"device_versions"},headers=headers).json
                self.assertEqual(state["ai_engine_version"],local)
                self.assertEqual({(r["device"],r["versionCode"]) for r in state["devices"]},{("xiaomi",71),("redmi",71)})
            finally:
                roles.close()
