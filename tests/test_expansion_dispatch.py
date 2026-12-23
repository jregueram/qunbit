from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from engines.quantum import expansion_dispatch as d


class Provider:
    ROUTES={r:dict(pool="shared",unit="seconds",blocker="allocation") for r in ("a","b")}
    def __init__(self):self.calls=[];self.drop=False
    def prepare(self,route,case):return dict(hardware_executed=False,data=case)
    def admission(self,route,prepared,directory,now):
        return dict(authorized=True,zero_cost_ceiling=True,disclosure_permitted=True,rights_research=True,
                    expires=300,allocation_id="demo-period",pool="shared",unit="seconds",remaining=10,
                    units=6,physical_id="chip-"+route,mode="physical")
    def submit(self,route,prepared,reservation):
        self.calls.append(reservation["idempotency_key"])
        if self.drop:raise TimeoutError()
        return "external-one"
    def reconcile(self,route,key,reservation):return "external-one" if key in self.calls else None
    def retrieve(self,route,job,reservation):
        return dict(status="completed",mode="physical",physical_id="chip-"+route,provider_id=job,
                    shots_requested=20,shots_returned=18,shots_accepted=16,result={"counts":{"1":16}},cost_chf=0)


class ReservationTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory();self.addCleanup(tmp.cleanup);self.path=Path(tmp.name)
        self.p=Provider()
        with closing(d.connect(self.path)):pass
    def runjob(self,r="a",ex="experiment",case=None):
        return d.dispatch(self.path,r,case or {"cutoff":20},experiment=ex,
                          deadline=60,adapter=self.p,now_fn=lambda:30)
    def test_concurrent_duplicate_and_shared_quota(self):
        with ThreadPoolExecutor(max_workers=6) as pool: results=list(pool.map(lambda _:self.runjob(),range(6)))
        self.assertEqual(len(self.p.calls),1)
        self.assertEqual(len({r["id"] for r in results}),1)
        self.assertEqual(self.runjob("b")["state"],"quota_reserved")
        with self.assertRaises(ValueError):self.runjob(case={"cutoff":22})
    def test_ambiguous_send_is_recovered_and_late_receipt_is_immutable(self):
        self.p.drop=True
        v=self.runjob();self.assertEqual(v["state"],"uncertain")
        self.assertEqual(self.runjob()["state"],"uncertain")
        first=d.poll(self.path,v["id"],adapter=self.p,now_fn=lambda:75)
        self.assertEqual((first["state"],first["received"]),("late",75))
        self.assertEqual(d.poll(self.path,v["id"],adapter=self.p,now_fn=lambda:80),first)
        self.assertEqual(len(self.p.calls),1)
        self.assertFalse((self.path/"paper_v2.sqlite3").exists())
    def test_two_gateways_cannot_double_charge_one_identical_physical_replica(self):
        original=self.p.admission
        self.p.admission=lambda *args:dict(original(*args),remaining=500,physical_id="canonical-machine")
        first=self.runjob("a"); alias=self.runjob("b")
        self.assertEqual((alias["state"],alias["id"],alias["original_route"]),
                         ("same_hardware_reserved",first["id"],"a"))
        self.assertEqual(len(self.p.calls),1)

    def test_no_quota_cost_consent_or_unbounded_authority(self):
        orig=self.p.admission
        for key in ("authorized","zero_cost_ceiling","disclosure_permitted","rights_research","remaining","units"):
            self.p.admission=lambda *a,k=key:dict(orig(*a),**{k:False})
            self.assertEqual(self.runjob()["state"],"pending_access")
        self.assertEqual(self.p.calls,[])


class SchedulerTests(TestCase):
    def setUp(self):
        from types import SimpleNamespace
        from engines.quantum import expansion_worker as w
        from engines.quantum import expansion_photonic_optimization as f
        self.w=w
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.path=Path(self.tmp.name)
        spec=f.prepare("quandela-ascella")["payload"]["spec"]
        self.q=SimpleNamespace(key="a"*64,weekly=True,expires=1000,spec=spec)
        self.catalog={r:(None,dict(priority=i+1,market_spec_sizes=[8],market_weekly_only=True)) for i,r in enumerate(("a","b","c"))}
        with closing(d.connect(self.path)) as db,db:
            db.executescript(w.STATE)
            db.execute("INSERT INTO market_questions VALUES(?,?,?,?,?,?,?)",(self.q.key,"weekly",10,self.q.expires,d.encode(spec),1.,"test"))
            db.executemany("INSERT INTO route_controls VALUES(?,1,?)",[(r,10) for r in self.catalog])
    def test_denial_does_not_starve_next_provider_and_carries_sealed_hash(self):
        from unittest.mock import patch
        with patch.object(d,"catalog",return_value=self.catalog),patch.object(d,"dispatch",side_effect=[{"state":"pending_access"},{"state":"submitted"}]) as send:
            self.assertEqual(self.w.dispatch_ranked(self.path,[(1,self.q)],20),"submitted")
            self.assertEqual([x.args[1] for x in send.call_args_list],["a","b"])
            self.assertTrue(all(x.args[2]["source_hash"]==self.q.key for x in send.call_args_list))
            self.assertTrue(all(x.args[2]["cutoff"]==10 for x in send.call_args_list))
        with patch.object(d,"catalog",return_value=self.catalog),patch.object(d,"dispatch",return_value={"state":"submitted"}) as send:
            self.assertEqual(self.w.dispatch_ranked(self.path,[(1,self.q)],21),"submitted")
            self.assertEqual(send.call_args.args[1],"c")
    def test_ambiguous_dispatch_stops_and_nonweekly_is_excluded(self):
        from unittest.mock import patch
        with patch.object(d,"catalog",return_value=self.catalog),patch.object(d,"dispatch",return_value={"state":"uncertain"}) as send:
            self.assertEqual(self.w.dispatch_ranked(self.path,[(1,self.q)],20),"uncertain")
            self.assertEqual(send.call_count,1)
        self.q.weekly=False
        with patch.object(d,"catalog",return_value=self.catalog),patch.object(d,"dispatch") as send:
            self.assertEqual(self.w.dispatch_ranked(self.path,[(1,self.q)],21),"shadow")
            send.assert_not_called()
    def test_checks_are_bounded_and_opt_in_is_required(self):
        from unittest.mock import patch
        with patch.object(d,"catalog",return_value=self.catalog),patch.object(d,"dispatch",return_value={"state":"quota_reserved"}) as send:
            self.assertEqual(self.w.dispatch_ranked(self.path,[(1,self.q)],20,max_checks=1),"shadow")
            self.assertEqual(send.call_count,1)
        with closing(d.connect(self.path)) as db,db:
            db.execute("UPDATE route_controls SET enabled=0")
        with patch.object(d,"catalog",return_value=self.catalog),patch.object(d,"dispatch") as send:
            self.assertEqual(self.w.dispatch_ranked(self.path,[(1,self.q)],21),"shadow")
            send.assert_not_called()


    def test_economic_failure_remains_visible_without_blocking_qpu(self):
        from unittest.mock import patch
        import json
        with patch.object(self.w,"_host_call",side_effect=ModuleNotFoundError("optional dependency")),patch.object(self.w,"host_resources",return_value={}),patch.object(self.w,"questions",return_value=[(1,self.q)]),patch.object(self.w,"dispatch_ranked",return_value="shadow") as send:
            self.assertEqual(self.w.step(self.path,now=30),"shadow")
            send.assert_called_once()
        with closing(d.connect(self.path)) as db:
            status=json.loads(db.execute("SELECT body FROM expansion_stats WHERE name='study_health'").fetchone()[0])
        self.assertEqual(status["state"],"error")
        self.assertEqual(status["error"],"ModuleNotFoundError")

    def test_host_study_failure_and_success_are_distinct(self):
        from unittest.mock import patch
        import json
        with patch.object(self.w,"_host_call",return_value={"priced":0}),patch.object(self.w,"host_resources",return_value={}),patch.object(self.w,"questions",return_value=[]):
            self.assertEqual(self.w.step(self.path,now=31,send=False),"observed")
        with closing(d.connect(self.path)) as db:
            status=json.loads(db.execute("SELECT body FROM expansion_stats WHERE name='study_health'").fetchone()[0])
        self.assertEqual(status,{"state":"ok","at":31})
