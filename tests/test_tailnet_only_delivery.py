"""The selected private transport must never call USB tools."""
from contextlib import closing
from pathlib import Path
import json,sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch
from scripts import tablet_delivery as delivery

def test_tailnet_only_waits_for_real_app_reports():
    with TemporaryDirectory() as tmp:
        root=Path(tmp);data=root/"data/qunbit-v02";data.mkdir(parents=True)
        meta={"versionCode":88,"versionName":"2.0.0-beta.37","sha256":"a"*64,"size":123}
        (data/"verified-android-release.json").write_text(json.dumps(meta))
        (data/"android-delivery-policy.json").write_text('{"transport":"tailnet_only"}')
        with closing(sqlite3.connect(data/"qwen-devices.sqlite3")) as db,db:
            db.execute("CREATE TABLE android_versions(name TEXT,code INTEGER,version TEXT,reported REAL)")
            db.executemany("INSERT INTO android_versions VALUES(?,?,?,?)",[
                ("Xiaomi 23043RP34G",88,"2.0.0-beta.37",100),
                ("Redmi 25028RN03Y",87,"2.0.0-beta.36",100)])
        with patch.object(delivery,"adb",side_effect=AssertionError("ADB forbidden")) as adb:
            r=delivery._retry(root)
            adb.assert_not_called()
        assert r["tablet"]["state"]=="app_reported"
        assert r["redmi"]["state"]=="waiting_tailnet_report"
        with closing(sqlite3.connect(data/"delivery-history/transitions.sqlite3")) as db:
            assert db.execute("SELECT target,phase FROM events").fetchall()==[("tablet","app_reported")]
