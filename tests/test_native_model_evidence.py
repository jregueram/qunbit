"""Bounded native sources and deterministic portable evaluation on synthetic journals."""
from contextlib import closing
from datetime import datetime,timezone
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from agents import native_model_evidence as m
from learning import netprob_study as v


class Source:
    def __init__(self,at):
        self.now=at
    def packet(self):
        return dict(received=self.now,minimum_btc=".00006",minimum_usd=".5",lot_decimals=8,
                    compact=dict(returns_bps=[1]*12,spread_bps=1,range_bps=20))
    def book(self):
        return v.Book(D(50000),D(50001),D(1),D(1),self.now,self.now,self.now)


class NativeRoles(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.now=200000.
        self.state=dict(mode="paper",native_portfolio=dict(reference="USD",owner="NEVER_EXPORT"),
            _native_ops=dict(at=m.iso(self.now),health=dict(free=2**30,quick_check="ok",bytes=128),
                             storage=dict(reviews=21,cycles=2,bytes=128)))

    def make_study(self):
        f=Source(self.now-3000)
        def tick():
            v.tick(self.root,f,lambda x:dict(state="other_resident"),lambda:f.now)
        for i in range(2):
            f.now=self.now-3000+i*1800
            tick()
            f.now+=5
            tick()
            f.now+=901
            tick()

    def make_trend(self):
        with closing(sqlite3.connect(self.root/"native-horizons-v95.sqlite3")) as db,db:
            db.execute("""CREATE TABLE forecasts (bar INTEGER,horizon INTEGER,
                frozen REAL,target INTEGER,predicted REAL,receipt TEXT,realized REAL,observed REAL)""")
            for i in range(43):
                bar=int(self.now-1200+i)
                obs=self.now-40+i
                content=dict(kind="mature_label_ridge_research_v95",authority=False,quote_currency="USDT",
                             training_through=bar,observed_at=bar+1)
                db.execute("INSERT INTO forecasts VALUES(?,?,?,?,?,?,?,?)",
                    (bar,900,bar+1,bar+900,.01,json.dumps(content),.1 if i>20 else -.1,obs))

    def make_pairs(self):
        from learning import paired15, timed_probes
        with closing(sqlite3.connect(self.root/paired15.FILE)) as db,db:
            db.executescript(paired15.SCHEMA)
            db.executescript(timed_probes.SCHEMA)
            db.execute("CREATE TABLE operational_observations(cycle TEXT,market TEXT,at REAL,status TEXT,body TEXT)")
            def quote(t,price=1):
                return dict(ask=str(price+.001),bid=str(price),ask_size="100",bid_size="100",
                            bid_at=t-1,ask_at=t-1,received_at=t)
            for j in range(3):
                t=int(self.now)-4000+2000*j
                for k in range(14):
                    s=dict(at=t+4,market=f"gate:PRIVATE{k}_USDT",currency="USDT",base=f"PRIVATE{k}",
                        bar=t,signal_cycle=str(t+k),quote=quote(t+2),step=".01",min_quantity="1",
                        min_notional="3",fee_fraction=.002,minimum_fee=".05",slippage=.0005,
                        closed_bars=[[t-i*300,1-i*.0001,t+1] for i in reversed(range(40))],
                        committee=dict(factor=1.,veto=False,source_cycle=str(t+k),source_roles=[
                            dict(data_at=m.iso(t),applied=True)]))
                    timed_probes.observe(db,s)
                    paired15.mark(db,s["market"],"USDT",s["base"],quote(t+908,1.1 if j==0 else .9),
                        {name:s[name] for name in ("min_quantity","min_notional","step")},t+910,"scheduled_l2")

    def test_q_policy_uses_past_payoff_and_common_future_lot(self):
        self.make_pairs()
        packet=m.extract(self.root,self.state,self.now)
        self.assertNotIn("PRIVATE",json.dumps(packet))
        data=m.calculate(packet)
        fit=data[33]["metrics"]["by_currency"]["USDT"]
        self.assertEqual((fit["trained"],fit["evaluated"],fit["long"]),(14,14,14))
        self.assertLess(fit["net"],0)
        self.assertEqual(fit["vs_always_long"],0)
        self.assertEqual(data[21]["metrics"]["pairs"],14)
        self.assertFalse(data[34]["metrics"]["beats_references"])
        self.assertFalse(data[34]["metrics"]["promotion"])
        self.assertTrue(data[33]["metrics"]["shadow_only"])

    def test_missing_coverage_is_explicit(self):
        data=m.opinions(self.root,self.state,self.now)
        self.assertEqual(set(data),set(m.ROLES))
        for role,r in data.items():
            self.assertEqual(set(r),{"summary","data_at","metrics","source","status","kind","quality","duration_ms"})
            if role not in (28,31):
                self.assertEqual(r["status"],"sin datos")
                self.assertEqual(r["metrics"],{})
                self.assertTrue(r["quality"])

    def test_preserve_checks_and_strip_identifiers(self):
        self.state["_native_ops"]["health"]["quick_check"]="NEVER_EXPORT path error"
        packet=m.extract(self.root,self.state,self.now)
        self.assertNotIn("NEVER_EXPORT",json.dumps(packet))
        ops=m.calculate(packet)
        self.assertEqual(ops[28]["metrics"]["quick_check"],"failed")
        self.assertEqual(ops[28]["kind"],"diagnóstico")
        self.assertEqual(ops[31]["metrics"]["review_rows"],21)
        self.assertEqual(ops[31]["metrics"]["cycles"],2)

    def test_only_native_paper(self):
        self.assertEqual(m.opinions(self.root,dict(self.state,mode="live"),self.now),{})
        self.state["native_portfolio"]["reference"]="CHF"
        self.assertEqual(m.opinions(self.root,self.state,self.now),{})

    def test_causal_prediction_and_consumed_label(self):
        self.make_study()
        a=m.opinions(self.root,self.state,self.now)
        self.assertEqual(a[6]["metrics"]["evaluated"],2)
        self.assertEqual(a[6]["metrics"]["positive"],0)
        self.assertAlmostEqual(a[30]["metrics"]["empirical_brier"],1/144)
        self.assertEqual(a[32]["metrics"]["last_label"],0)
        self.assertEqual(a[32]["metrics"]["version"],1)
        self.state["asof"]=m.iso(self.now-600)
        b=m.opinions(self.root,self.state,self.now)
        self.assertEqual(b[6]["metrics"]["evaluated"],1)
        self.assertEqual(b[32]["status"],"sin datos")
        self.assertEqual(b[28]["status"],"funcional")
        self.assertEqual(b[28]["data_at"],m.iso(self.now))

    def test_tamper_prevents_calibration(self):
        self.make_study()
        with closing(sqlite3.connect(self.root/v.ROOT/v.FILE)) as db,db:
            db.execute("UPDATE samples SET net_cents=9000")
        a=m.opinions(self.root,self.state,self.now)
        self.assertEqual(a[6]["status"],"sin datos")
        self.assertEqual(a[30]["status"],"sin datos")
        self.assertEqual(a[32]["status"],"sin datos")

    def test_expired_and_future_are_not_ready(self):
        self.make_study()
        self.state["_native_ops"]["at"]=m.iso(self.now+1)
        self.assertEqual(m.opinions(self.root,self.state,self.now)[28]["status"],"sin datos")
        self.assertEqual(m.opinions(self.root,self.state,self.now+9000)[30]["status"],"sin datos")

    def test_drift_uses_twenty_plus_twenty_nonflat_outcomes_no_future(self):
        self.make_trend()
        row=m.opinions(self.root,self.state,self.now)[29]
        self.assertEqual(row["metrics"]["recent_hit_rate"],1)
        self.assertEqual(row["metrics"]["prior_hit_rate"],0)
        self.state["asof"]=m.iso(self.now-10)
        self.assertEqual(m.opinions(self.root,self.state,self.now)[29]["status"],"sin datos")

    def test_portable_without_repo_or_site_packages(self):
        self.make_pairs()
        self.make_trend()
        self.make_study()
        packet=m.extract(self.root,self.state,self.now)
        raw=json.dumps(packet,sort_keys=True)
        self.assertLess(len(raw.encode()),8192)
        command="""import runpy,json,sys
f=runpy.run_path(sys.argv[1])['calculate']
print(json.dumps(f(json.loads(sys.stdin.read())),sort_keys=True))"""
        result=subprocess.run([sys.executable,"-I","-S","-B","-c",command,str(Path(m.__file__).resolve())],
            input=raw,text=True,capture_output=True,check=True,cwd=self.root,timeout=5)
        self.assertEqual(json.loads(result.stdout),json.loads(json.dumps(m.calculate(packet))))
        self.assertEqual(json.dumps(packet,sort_keys=True),raw)

