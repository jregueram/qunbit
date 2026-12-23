from contextlib import closing
import json
import sqlite3
from unittest.mock import patch
import pytest
from learning.discard_followup import SCHEMA,close_overdue
from scripts import release_host,tablet_delivery,release_transition,tailnet_release


def test_old_deadlines_without_backfill():
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(SCHEMA)
        db.executescript("create table native_epoch(id,plan_sha);insert into native_epoch values(1,'new');")
        for i,(epoch,state) in enumerate([('old','pending'),('new','pending'),('old','measured')]):
            db.execute("insert into probes(epoch,cycle,market,due,state) values(?,?,'X',1,?)",(epoch,i,state))
        close_overdue(db,db,'old',100)
        assert db.execute("select count(*) from probes where state='pending'").fetchone()==(2,)
        close_overdue(db,db,'new',100)
        close_overdue(db,db,'new',100)
        assert db.execute("select state,measured from probes order by cycle").fetchall()==[
            ('expired',None),('pending',None),('measured',None)]


def test_receipt_only_needs_private_publication_and_both_host_proofs(tmp_path,monkeypatch):
    root=tmp_path
    meta={'versionCode':115,'versionName':'v115','sha256':'a'*64}
    plan={'channel':'tailnet','origin':'https://example.ts.net','apk':meta}
    data=root/'data/qunbit-v02'
    data.mkdir(parents=True)
    (data/'android-delivery-policy.json').write_text('{"transport":"tailnet_only"}')
    directory=root/'.tools/qunbit-tailnet/android'
    directory.mkdir(parents=True)
    (directory/'latest.json').write_text(json.dumps(meta))
    monkeypatch.setattr(tailnet_release,'fetch',lambda *a:json.dumps(meta).encode())
    for target,phase in [('publication','full_download_verified'),('desktop','verified'),('server','verified')]:
        assert not tablet_delivery.receipts_only(root,plan,meta)
        release_transition.event(root,meta,target,phase,{'ok':True})
    assert tablet_delivery.receipts_only(root,plan,meta)
    monkeypatch.setattr(tailnet_release,'fetch',lambda *a:b'{}')
    assert not tablet_delivery.receipts_only(root,plan,meta)


@pytest.mark.parametrize('running',[True,False])
def test_readonly_retry_is_offline_only(tmp_path,running):
    source=tmp_path/'source.sqlite3'
    dest=tmp_path/'snapshot.sqlite3'
    with closing(sqlite3.connect(source)) as db:
        db.execute('create table evidence(x)')
    original=sqlite3.connect
    calls=[]
    def connect(name,**kw):
        calls.append(str(name))
        if len(calls)==2:
            ex=sqlite3.OperationalError('read only')
            ex.sqlite_errorcode=sqlite3.SQLITE_READONLY
            raise ex
        return original(name,**kw)
    with patch.object(release_host,'active_port',return_value=running),patch.object(sqlite3,'connect',connect):
        if running:
            with pytest.raises(sqlite3.OperationalError):
                release_host.backup_one(source,dest)
            assert not any('mode=rw' in s for s in calls)
        else:
            release_host.backup_one(source,dest)
            assert calls[-1].endswith('mode=ro')
            with closing(original(dest)) as db:
                assert db.execute('select * from evidence').fetchall()==[]
