"""Regressions for attributable consultative agent runs against retained, rotating sources."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from agents import role_advisory as advisory, role_inference, role_learning, role_vectors


class RoleAdvisoryTest(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.when=time.time()-20
        self.iso=datetime.fromtimestamp(self.when,timezone.utc).isoformat()
        with closing(sqlite3.connect(self.root/"agents.sqlite3")) as db,db:
            db.executescript("""CREATE TABLE roles(id PRIMARY KEY,suspended);
                CREATE TABLE reviews(role,output,cycle); CREATE TABLE cycles(seq,cycle,at);""")
            db.execute("INSERT INTO cycles VALUES(1,'100',?)",(self.iso,))
            for role in range(1,41):
                raw=json.dumps(dict(status="funcional" if role!=9 else "sin datos",source="observación %d"%role,
                    metrics={"n":role},summary="Dictamen previo del rol %d"%role,data_at=self.iso),ensure_ascii=False)
                db.execute("INSERT INTO roles VALUES(?,0)",(role,))
                db.execute("INSERT INTO reviews VALUES(?,?,'100')",(role,raw))
        self.urgent=lambda d,n: False
        skills=patch.object(advisory,"skill_context",return_value=([],[]))
        skills.start()
        self.addCleanup(skills.stop)
        self.exercise = lambda role,source,fingerprint: {"question":"¿Qué cifra consta en esta medición?",
            "evidence":{"medición":role},"choices":{"A":"Medición verificada %d"%role,"B":"Otro dato","C":"Sin cobertura"},
            "expected":"A","source_status":"sin datos" if role==9 else "funcional"}
        questions=patch.object(advisory,"exercise",self.exercise)
        questions.start()
        self.addCleanup(questions.stop)


    def test_priority_rotation_full_coverage_and_measured_study(self):
        called=[]
        def fake(rows,packets,model):
            ids=[p["id"] for p in packets]
            self.assertEqual(ids,[r["role"] for r in rows])
            self.assertTrue(all(advisory.assignment(i)["model"]==model for i in ids))
            called.extend(ids)
            self.assertTrue(all("expected" not in p for p in packets))
            return {key:"A" for key in ids}
        self.assertEqual(advisory.step(self.root,generate=fake,priority=lambda d,n:True),"pretrade_priority")
        self.assertFalse(called)
        with closing(sqlite3.connect(self.root/"agents.sqlite3")) as db,db:
            db.execute("DELETE FROM reviews")
        for _ in range(20):
            if advisory.step(self.root,generate=fake,priority=self.urgent)=="idle":
                break
        self.assertEqual(sorted(called),list(range(1,41)))
        self.assertEqual(len({advisory.assignment(r)["model"] for r in called}),8)
        statuses=advisory.status(self.root)["roles"]
        self.assertTrue(all(v["receipt"]["actual_model"]==v["assigned_model"] and
                            v["state"]=="completed" for v in statuses.values()))
        self.assertEqual(statuses[9]["receipt"]["source_status"],"sin datos")
        def vectors(model,texts):
            dim=1024 if model=="bge-m3:latest" else 768
            return [[1.]+[float(i+1)]+[0.]*(dim-2) for i in range(len(texts))]
        for _ in range(2):
            self.assertEqual(role_vectors.index_one(self.root,vectors),"completed")
        self.assertEqual(role_vectors.index_one(self.root,vectors),"idle")
        hits=role_learning.related(self.root,32)
        self.assertEqual({h["model"] for h in hits},{"bge-m3:latest","nomic-embed-text:latest"})
        inputs=role_learning.inputs(self.root,time.time())
        self.assertEqual({i["role"] for i in inputs},{6,30,32})
        self.assertTrue(all(i["measurement"]["metrics"]["n"]==i["role"] for i in inputs))
        self.assertFalse(advisory.context(self.root,now=self.when-1))
        with closing(advisory.connect(self.root)) as db:
            self.assertTrue(all(hashlib.sha256(r["source_json"].encode()).hexdigest()==r["fingerprint"]
                                for r in db.execute("SELECT * FROM role_receipts")))

    def test_wrong_answer_has_receipt_but_stays_out_of_learning_and_finance(self):
        def choices(rows,packets,model):
            return {r["role"]:("B" if r["role"]==1 else "A") for r in rows}
        advisory.step(self.root,generate=choices,priority=self.urgent)
        row=advisory.status(self.root)["roles"][1]
        self.assertEqual(row["state"],"retrying")
        self.assertIsNone(row["receipt"])
        self.assertFalse(advisory.context(self.root,roles={1}))
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual(tuple(db.execute("SELECT choice,expected,correct FROM role_choices WHERE role=1").fetchone()),("B","A",0))


    def test_incorrect_selection_retry_limit_preserves_rejection(self):
        advisory.snapshot(self.root,time.time())
        with closing(advisory.connect(self.root)) as db,db:
            db.execute("UPDATE role_receipts SET state='suspended' WHERE role!=23")
        calls=[]
        def wrong(rows,packets,model):
            calls.extend(r["role"] for r in rows)
            return {p["id"]:next(k for k,v in p["choices"].items() if v=="Otro dato") for p in packets}
        now=time.time()
        for i in range(4):
            advisory.step(self.root,now=now+i*400,generate=wrong,priority=self.urgent)
        self.assertEqual(calls,[23,23,23])
        with closing(advisory.connect(self.root)) as db,db:
            self.assertEqual(tuple(db.execute("SELECT state,attempts,error,grounding FROM role_receipts WHERE role=23").fetchone()),
                ("rejected",3,"IncorrectSelectionLimit","contradicted"))
            self.assertEqual(db.execute("SELECT count(*) FROM role_choices WHERE role=23 AND correct=0").fetchone()[0],3)
        self.assertFalse(advisory.context(self.root,roles={23}))
        self.assertIsNone(advisory.status(self.root)["roles"][23]["receipt"])
        # Legacy backlog with the same three actual incorrect choices must not invoke again.
        with closing(advisory.connect(self.root)) as db,db:
            db.execute("UPDATE role_receipts SET state='retrying',error='IncorrectSelection',next_try=0 WHERE role=23")
        advisory.step(self.root,now=now+2000,generate=wrong,priority=self.urgent)
        self.assertEqual(calls,[23,23,23])
        # Fresh source cohort can be explicitly requested and validated independently.
        with closing(sqlite3.connect(self.root/"agents.sqlite3")) as db,db:
            db.execute("INSERT INTO cycles VALUES(2,'200',?)",(self.iso,))
            raw=json.dumps(dict(status="funcional",source="new observation",metrics={"n":23},summary="new evidence",data_at=self.iso))
            db.execute("INSERT INTO reviews VALUES(23,?,'200')",(raw,))
        self.assertEqual(advisory.snapshot(self.root,now+2400,(23,)),"200")
        def right(rows,packets,model):
            return {p["id"]:next(k for k,v in p["choices"].items() if v not in ("Otro dato","Sin cobertura")) for p in packets}
        advisory.step(self.root,now=now+2400,generate=right,priority=self.urgent)
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual(tuple(db.execute("SELECT state,grounding FROM role_receipts WHERE role=23 AND cycle='200'").fetchone()),("completed","supported"))
            self.assertEqual(db.execute("SELECT count(*) FROM role_choices WHERE cycle='100' AND role=23 AND correct=0").fetchone()[0],3)

    def test_validation_is_per_id_and_exact_model(self):
        rows=[{"role":1},{"role":3}]
        model=advisory.assignment(1)["model"]
        from contextlib import nullcontext
        packets=[]
        for r in rows:
            spec=self.exercise(r["role"],None,None)
            packets.append({**{k:spec[k] for k in ("question","choices","evidence")},"id":r["role"],"role":"demo"})
        for response,actual in [({"1":"A"},model),({"1":"A","3":"Z"},model),({"1":"A","3":"B"},"otro-modelo")]:
            envelope={"model":actual,"message":{"content":json.dumps(response)},"done":True}
            with patch.object(role_inference,"compute_slot",lambda **k:nullcontext()),patch.object(
                role_inference,"background_request",lambda *a,**k:envelope),self.assertRaises(ValueError):
                role_inference.infer(rows,packets,model)

    def test_after_bootstrap_only_requested_roles_and_learning_are_scheduled(self):
        for _ in range(20):
            state=advisory.step(self.root,generate=lambda rows,packets,m:{r["role"]:"A" for r in rows},priority=self.urgent)
            if state=="idle":break
        now=time.time()+7200
        with closing(sqlite3.connect(self.root/"agents.sqlite3")) as db,db:
            for seq in (2,3):
                key=str(seq*100)
                db.execute("INSERT INTO cycles VALUES(?,?,?)",(seq,key,self.iso))
                db.execute("INSERT INTO reviews SELECT role,output,? FROM reviews WHERE cycle='100'",(key,))
                if seq==2:
                    db.commit()
                    self.assertEqual(advisory.snapshot(self.root,now),"100")
                    self.assertEqual(advisory.snapshot(self.root,now,(3,13)),"200")
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual([(r["role"],r["state"]) for r in db.execute(
                "SELECT role,state FROM role_receipts WHERE cycle='200' ORDER BY role")],[(3,"pending"),(13,"pending")])
        evidence={"financial":{"status":"measured","closed_episodes":4},"experiments":{"outcomes":9}}
        advisory.request_learning(self.root,evidence)
        advisory.request_learning(self.root,evidence)
        self.assertEqual(advisory.snapshot(self.root,now+10),"300")
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT role FROM role_receipts WHERE cycle='300' ORDER BY role")],[6,30,32])
            self.assertEqual(db.execute("SELECT count(*) FROM learning_requests").fetchone()[0],1)
        def embeddings(model,texts):
            size=1024 if model=="bge-m3:latest" else 768
            return [[1.,float(i)]+[0.]*(size-2) for i in range(len(texts))]
        for _ in range(4):self.assertEqual(role_vectors.index_one(self.root,embeddings),"completed")
        self.assertEqual(role_vectors.index_one(self.root,embeddings),"idle")
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM vector_runs WHERE cycle='200'").fetchone()[0],0)
            self.assertEqual([r[0] for r in db.execute("SELECT n FROM vector_runs WHERE cycle='300'")],[3,3])
        report=advisory.status(self.root)
        self.assertEqual(report["roles"][1]["latest_source_cycle"],"100")
        self.assertEqual(report["roles"][13]["latest_source_cycle"],"200")
        self.assertEqual(report["roles"][30]["latest_source_cycle"],"300")

    def test_deepseek_native_choices_never_receive_the_expected_answer(self):
        from contextlib import nullcontext
        rows=[{"role":6}]
        packets=[{"id":6,"role":"demo","question":"¿Qué ocurrió?","evidence":{"medida":1},"choices":{"A":"Uno","B":"Dos"}}]
        def respond(endpoint,payload,timeout,yield_to):
            self.assertEqual(endpoint,"/api/generate")
            self.assertTrue(payload["raw"])
            self.assertNotIn("expected",payload["prompt"])
            self.assertTrue(payload["prompt"].endswith("</think>\n\n"))
            return {"model":"deepseek-r1:8b","done":True,"response":'{"6":"B"}'}
        with patch.object(role_inference,"compute_slot",lambda **kw:nullcontext()),patch.object(role_inference,"background_request",respond):
            result=role_inference.infer(rows,packets,"deepseek-r1:8b")
        self.assertEqual(result,{6:"B"})

    def test_takeover_requeues_unanswered_claim_and_archives_older_protocol(self):
        advisory.snapshot(self.root,time.time())
        with closing(advisory.connect(self.root)) as db,db:
            db.execute("UPDATE role_receipts SET state='running',started=100,attempts=1 WHERE role IN (1,3)")
            db.execute("INSERT INTO cohorts(seq,cycle,source_at,captured) VALUES(2,'old',?,?)",(self.iso,self.when))
            db.execute("""INSERT INTO role_receipts(cycle,role,fingerprint,source_json,source_at,source_status,
                requested_model,state,started) SELECT 'old',role,fingerprint,source_json,source_at,source_status,
                requested_model,'running',100 FROM role_receipts WHERE role=1 AND cycle='100'""")
        self.assertEqual(advisory.recover_previous_worker(self.root,time.time()),3)
        self.assertEqual(advisory.recover_previous_worker(self.root,time.time()),0)
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT state FROM role_receipts WHERE cycle='100' AND role IN (1,3)")],
                             ["retrying","retrying"])
            self.assertEqual(db.execute("SELECT state FROM role_receipts WHERE cycle='old'").fetchone()[0],"superseded")
            self.assertEqual(db.execute("SELECT count(*) FROM batch_attempts WHERE state='interrupted'").fetchone()[0],2)
            self.assertIsNone(db.execute("SELECT actual_model FROM role_receipts WHERE role=1 AND cycle='100'").fetchone()[0])

    def test_overdue_retry_precedes_new_background_demand_but_not_orders(self):
        (self.root/"role-refresh-policy.json").write_text(json.dumps({"enabled":True,"interval_s":1800}))
        now=time.time()
        advisory.snapshot(self.root,now-2000)
        with closing(advisory.connect(self.root)) as db,db:
            db.execute("UPDATE role_receipts SET state='completed' WHERE role NOT IN (14,23)")
            db.execute("UPDATE role_receipts SET state='retrying',next_try=?,attempts=2 WHERE role=14",(now-910,))
            db.execute("UPDATE role_receipts SET state='retrying',next_try=?,attempts=1 WHERE role=23",(now-5,))
        picked=[]
        def fail(rows, packets, model):
            picked.extend(r["role"] for r in rows)
            raise ValueError("fixture")
        with patch.object(advisory,"demand_roles",return_value=(23,)):
            self.assertEqual(advisory.step(self.root,now=now,generate=fail,priority=lambda *_:True),"pretrade_priority")
            self.assertEqual(picked,[])
            advisory.step(self.root,now=now,generate=fail,priority=self.urgent)
            self.assertEqual(picked,[14])
            advisory.step(self.root,now=now+1,generate=fail,priority=self.urgent)
            self.assertEqual(picked,[14,23])

    def test_bounded_failure_and_contention_is_free(self):
        now=time.time()
        advisory.snapshot(self.root,now)
        with closing(advisory.connect(self.root)) as db,db:
            db.execute("UPDATE role_receipts SET state='completed' WHERE role!=23")
            db.execute("UPDATE role_receipts SET attempts=3 WHERE role=23")
        def raise_busy(*args,**kwargs):
            raise advisory.ComputeBusy("test")
        def fail(*args,**kwargs):
            raise ValueError("fixture")
        self.assertEqual(advisory.step(self.root,now=now,generate=raise_busy,priority=self.urgent),"busy")
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual(tuple(db.execute("SELECT state,attempts FROM role_receipts WHERE role=23").fetchone()),("retrying",3))
        advisory.step(self.root,now=now+360,generate=fail,priority=self.urgent)
        with closing(advisory.connect(self.root)) as db:
            self.assertEqual(tuple(db.execute("SELECT state,attempts,error,next_try FROM role_receipts WHERE role=23").fetchone()),("rejected",4,"ValueError",0))
        self.assertEqual(advisory.step(self.root,now=now+1080,generate=fail,priority=self.urgent),"idle")

    def test_restart_and_suspend(self):
        advisory.snapshot(self.root,time.time())
        with closing(advisory.connect(self.root)) as db,db:
            db.execute("UPDATE role_receipts SET state='running', started=? WHERE role=1",(time.time()-500,))
        with closing(sqlite3.connect(self.root/"agents.sqlite3")) as db,db:
            db.execute("UPDATE roles SET suspended=1 WHERE id=1")
        model=advisory.assignment(1)["model"]
        advisory.step(self.root,generate=lambda rows,pkts,m:{r["role"]:"A" for r in rows},
                      priority=self.urgent)
        self.assertEqual(advisory.status(self.root)["roles"][1]["state"],"suspended")

if __name__=="__main__":
    unittest.main()
