"""Private delivery never requires a serial or a USB session."""
import json
from contextlib import closing
import sqlite3
from unittest.mock import patch

from backend import android_versions
from scripts import health_interval, release_transition, tablet_delivery, tailnet_release


def prepared(root):
    data=root/"data/qunbit-v02"
    data.mkdir(parents=True)
    meta=dict(versionCode=144,versionName="2.0.0-beta.93",sha256="c"*64,size=1024)
    (data/"verified-android-release.json").write_text(json.dumps(meta))
    (data/"android-delivery-policy.json").write_text('{"transport":"tailnet_only"}')
    channel=root/".tools/qunbit-tailnet/android"
    channel.mkdir(parents=True)
    (channel/"latest.json").write_text(json.dumps(meta))
    (root/".tools/approved-android.json").write_text(json.dumps(
        dict(channel="tailnet",origin="https://example.ts.net",apk=meta)))
    for target,phase in (("publication","full_download_verified"),("server","verified"),("desktop","verified")):
        release_transition.event(root,meta,target,phase,{})
    return data,meta


def send(data, device, model, code=144, name="2.0.0-beta.93"):
    body=dict(action="device_version_report",device_id=device,device_name=model,
              package="ch.investai.terminal",versionCode=code,versionName=name)
    import time
    android_versions.receive(data,"owner",body,time.time())


def test_signed_three_device_followup_without_serials(tmp_path):
    data,meta=prepared(tmp_path)
    assert tablet_delivery.pending(tmp_path)
    send(data,"a","Xiaomi 23043RP34G")
    send(data,"b","Redmi 25028RN03Y")
    send(data,"c","samsung SM-S942B",143,"2.0.0-beta.92")
    with (patch.object(tablet_delivery,"adb",side_effect=AssertionError("no USB")),
          patch.object(tailnet_release,"publish",side_effect=AssertionError("no republication")),
          patch.object(tailnet_release,"fetch",return_value=json.dumps(meta).encode())):
        first=health_interval.delivery_followup(tmp_path)
        assert first==dict(state="pendiente",devices=dict(tablet="app_reported",redmi="app_reported",
                                                        samsung="waiting_tailnet_report"))
        send(data,"c","Samsung SM-S942B",144,"wrong")
        assert tablet_delivery.retry(tmp_path)["samsung"]["state"]=="waiting_tailnet_report"
        send(data,"c","samsung SM-S942B")
        result=health_interval.delivery_followup(tmp_path)
        assert result["state"]=="comprobado"
        assert result["devices"]["samsung"]=="app_reported"
        assert not tablet_delivery.pending(tmp_path)
        assert health_interval.delivery_followup(tmp_path) is None
    with closing(sqlite3.connect(data/"delivery-history/transitions.sqlite3")) as db:
        assert db.execute("SELECT target FROM events WHERE phase='app_reported' ORDER BY target").fetchall()==[
            ("redmi",),("samsung",),("tablet",)]
        assert not db.execute("SELECT 1 FROM events WHERE phase='signed_package_verified'").fetchone()


def test_ambiguous_or_unrelated_handset_cannot_prove_installation(tmp_path):
    data,_=prepared(tmp_path)
    send(data,"a","samsung SM-S942B-Test")
    assert tablet_delivery.retry(tmp_path)["samsung"]["state"]=="waiting_tailnet_report"
    send(data,"b","samsung SM-S942B")
    send(data,"c","Samsung SM-S942B")
    state=tablet_delivery.retry(tmp_path)
    assert state["samsung"]["state"]=="ambiguous_tailnet_report"
    assert tablet_delivery.pending(tmp_path)
