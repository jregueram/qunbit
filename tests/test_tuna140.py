from contextlib import closing
from types import SimpleNamespace
import pytest
from engines.quantum import tuna_research93 as qi


class AuthorisationError(Exception):
    pass


class Provider:
    def get_setting(self, key): return 'mock'
    def _login_required(self, host): return False
    def get_backend_types(self):
        return [SimpleNamespace(model_dump=lambda **kw:dict(name='Tuna-9',id=6,is_hardware=True,enabled=True,status='idle'))]
    def get_queue(self, backend, user_only):
        assert backend==6 and user_only
        raise AuthorisationError('private')


def seed(tmp_path):
    p=qi.directory(tmp_path)
    key=qi.sha256(('Tuna-9'+qi.CIRCUIT+'128').encode()).hexdigest()
    with closing(qi.connect(p)) as db,db:
        db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)",
                   (key,'Tuna-9',6,42,'submitted',1,1,None))
    return p


@pytest.mark.parametrize('job,counts,valid',[(42,{'11':64,'00':64},True),(43,{'00':128},False),
    (42,{'01':123},False),(42,{'00':129,'10':-1},False),(42,{'XX':128},False)])
def test_receipt(tmp_path,job,counts,valid):
    p=seed(tmp_path)
    api=Provider()
    api.get_job_status=lambda **kw:'completed'
    data=dict(job_id=job,final_result=dict(results=counts,shots_done=128,shots_requested=128))
    api.get_final_result=lambda **kw:SimpleNamespace(model_dump=lambda **kw:data)
    r=qi.collect(api,p)
    assert r['status']=='login_required' and not r['queue_verified']
    assert bool(r.get('bell_receipt'))==valid
    assert 'private' not in (p/'status.json').read_text()
    if not valid:
        assert r['jobs'][0]['status']=='submitted'
    if valid:
        assert r['bell_receipt']['even']==128
        api.get_queue=lambda *a,**kw:object()
        api.get_final_result=lambda **kw:pytest.fail('duplicate')
        r=qi.collect(api,p)
        assert r['queue_verified'] and not r['execution_authority']

def test_spark_excludes_simulators():
    from scripts.qpu_link140 import spark_inventory
    from engines.quantum.open_quantum import OpenQuantumUnavailable
    row=dict(short_code="rigetti:cepheus",type="QPU",status="Online",accepting_jobs=True,spark_available=True)
    obj=SimpleNamespace(_account=lambda:"demo",_balance=lambda org:1,
        _pages=lambda *args:[row,dict(row,type="simulator",short_code="sim"),
          dict(row,spark_available=False,short_code="paid"),dict(row,accepting_jobs=False,short_code="offline")])
    assert spark_inventory(obj)=={"rigetti:cepheus":"spark_catalog_only"}
    def empty(org):
        raise OpenQuantumUnavailable("empty")
    obj._balance=empty
    assert spark_inventory(obj)=={"rigetti:cepheus":"blocked_balance"}


@pytest.mark.parametrize("provider",["dirac","felis"])
def test_probe_only(provider,monkeypatch):
    from scripts.qpu_link140 import check_grant
    from engines.quantum import expansion_photonic_grants as grants
    def probe(req):
        assert req['operation']=='probe' and not req['prepared']
        return dict(physical_id=req['binding'].get('machine','dirac-3'))
    monkeypatch.setattr(grants,'sdk',probe)
    assert check_grant(provider)
