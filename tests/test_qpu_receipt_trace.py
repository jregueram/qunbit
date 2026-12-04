import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from engines.quantum.ibm_provider import SHOTS
from engines.quantum.physical import bar_hash
from market_replay.qpu_receipt_trace import reconstruct_change, report
from paper_trading.v2_market import stamp


class ReceiptTraceTest(unittest.TestCase):
    start = 1_800_000_000
    key = "gate:ACN1_USDT"
    job = "physical-job"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.known = self.start + 324
        self.expires = self.start + 330
        schemas = {
            "qpu-evidence": """CREATE TABLE jobs(input_hash TEXT,created REAL,status TEXT,specs TEXT,job_id TEXT,
                backend TEXT,completed REAL,counts TEXT,error TEXT)""",
            "universe-strategy": """CREATE TABLE physical_decisions(job,market,side,outcome,first_at,last_at,payload);
                CREATE TABLE attempts(id,market,job,side,at,status,receipt)""",
            "paper_v2": """CREATE TABLE market_fills(request_id,market_key,side,at,origin,receipt);
                CREATE TABLE scans(cycle,at,report); CREATE TABLE cycles(id,decisions);
                CREATE TABLE advice_used(cycle,quantum_cycle); CREATE TABLE quantum_reports(signal_cycle,payload);
                CREATE TABLE fills(id,cycle,asset,side,at); CREATE TABLE core_qpu_decisions(job,asset,side,cycle,facts)""",
        }
        for name, schema in schemas.items():
            with closing(sqlite3.connect(self.root / (name+".sqlite3"))) as db, db:
                db.executescript(schema)

    def insert(self, dbname, table, *values):
        with closing(sqlite3.connect(self.root / (dbname+".sqlite3"))) as db,db:
            db.execute(f"INSERT INTO {table} VALUES("+",".join("?" for _ in values)+")",values)

    def record_job(self, assets=None, *, rejected=(), job=None, known=None):
        assets = [self.key] if assets is None else assets
        spec = dict(hash="measured",energies=[0.,1.,1.,1.],probabilities=[1.,0.,0.,0.],
                    last_close_utc=stamp(self.start))
        counts = {a:{"01" if a in rejected else "00":SHOTS} for a in assets}
        self.insert("qpu-evidence","jobs","batch",self.start,"completed",json.dumps(dict.fromkeys(assets,spec)),
                    job or self.job,"ibm_fixture",known or self.known,json.dumps(counts),None)

    def observe(self, first, *, last=None, side="sell", outcome="entrada_cambiada_o_no_disponible", **extra):
        p = dict(job_id=self.job,market_key=self.key,side=side,outcome=outcome,backend="ibm_fixture",
                 known_at=stamp(self.known),expires_at=stamp(self.expires),target_pct=0,accepted=True,
                 same_input=False,signal_cycle=17)
        p.update(extra)
        self.insert("universe-strategy","physical_decisions",self.job,self.key,side,outcome,first,last or first,json.dumps(p))

    def audit(self, until=None):
        return report(self.root,self.start,until or self.start+360)

    def test_hash_change_in_valid_window_is_not_a_physical_veto_or_order(self):
        self.record_job()
        self.observe(self.known+2,input_hash="observed")
        t = self.audit()["traces"][0]
        self.assertEqual(t["remaining_on_receipt_s"],6)
        self.assertEqual(t["stages"],["changed_input","scanner_record"])
        self.assertEqual(t["events"][1]["observed_hash"],"observed")
        self.assertEqual(t["events"][1]["at_utc"],stamp(self.known+2))

    def test_legacy_and_missing_input_have_separate_attribution(self):
        self.record_job()
        self.observe(self.known+1)
        self.observe(self.known+2,side="buy",same_input=True,outcome="qpu_objetivo_cero")
        self.observe(self.known+3,side="hold",input_hash=None)
        c = self.audit()["counts"]
        self.assertEqual(c["legacy_veto_reported"],1)
        self.assertEqual(c["legacy_input_difference_unspecified"],1)
        self.assertEqual(c["input_unavailable"],1)
        self.assertEqual(c["zero_target_veto"],0)
        self.assertEqual(c["scanner_record"],1)

    def test_future_latest_snapshot_is_not_used_and_expiry_is_exclusive(self):
        self.record_job()
        self.observe(self.known+1,last=self.known+4,input_hash="late")
        self.observe(self.expires,side="buy",same_input=True,outcome="qpu_objetivo_cero",input_hash="measured")
        self.assertEqual(self.audit(until=self.known+3)["traces"][0]["stages"],["scanner_record"])
        c = self.audit()["counts"]
        self.assertEqual(c["first_observation_of_outcome_after_expiry"],1)
        self.assertEqual(c["zero_target_veto"],0)

    def test_mismatched_metadata_is_not_attributed_to_scanner(self):
        self.record_job()
        self.observe(self.known+1,backend="other",input_hash="measured",same_input=True)
        c = self.audit()["counts"]
        self.assertEqual(c["journal_inconsistent"],1)
        self.assertEqual(c["accepted_without_scanner_evidence"],1)

    def test_counts_all_market_circuits_rejected_late_and_strategic(self):
        self.record_job([self.key,"gate:B"],rejected=["gate:B"])
        self.record_job(["kraken:XBTCHF"],job="late-job",known=self.expires+2)
        self.record_job(["__strategic_portfolio__"],job="weekly")
        c = self.audit()["counts"]
        self.assertEqual([c[k] for k in ("intraday_jobs","intraday_circuits","quality_accepted","quality_rejected",
                         "accepted_in_time","excluded_strategic_jobs","no_scanner_evidence")],[2,3,2,1,1,1,3])

    def test_no_fill_credit_for_wrong_hash_sidecar_manual_or_after_expiry(self):
        self.record_job()
        q = dict(job_id=self.job,backend="ibm_fixture",physical=True,asset=self.key,input_hash="measured",
                 target_pct=0,decision_at=self.known+1,expires_at=self.expires)
        for ref,origin,at,h in (("paper1","automatic",self.known+2,"measured"),("manual","manual",self.known+2,"measured"),
                               ("wrong","automatic",self.known+2,"different"),("late","automatic",self.expires,"measured")):
            self.insert("paper_v2","market_fills",ref,self.key,"sell",at,origin,json.dumps({"quantum":dict(q,input_hash=h)}))
        self.insert("universe-strategy","attempts","paper1",self.key,self.job,"sell",self.known+2,"executed",json.dumps(q))
        t = self.audit()["traces"][0]
        self.assertEqual([e["order"] for e in t["events"] if e["stage"]=="ledger_fill"],["paper1"])
        self.assertIn("order_attempt",t["stages"])
        self.assertIn("decision_used",t["stages"])

    def test_central_requires_asset_identity_and_current_physical_scan(self):
        self.record_job(["BTC","ETH"])
        proposals = {a:dict(physical_job_id=self.job,physical_backend="ibm_fixture",input_hash="measured",
                    exposure_source="qpu",physical_target_pct=0) for a in ("BTC","ETH")}
        self.insert("paper_v2","quantum_reports",6,json.dumps(dict(hardware={"job_id":self.job},assets=proposals)))
        self.insert("paper_v2","advice_used",7,6)
        self.insert("paper_v2","cycles",7,json.dumps({"ETH":"filled","BTC":"qpu_objetivo_cero"}))
        self.insert("paper_v2","scans",7,self.known+2,json.dumps({"BTC":{"quantum_status":"dictamen_fisico"},
                                                                 "ETH":{"quantum_status":"sin_dictamen_qpu"}}))
        self.insert("paper_v2","fills",1,7,"ETH","buy",self.known+2)
        c = self.audit()["counts"]
        self.assertEqual((c["scanner_record"],c["decision_used"],c["zero_target_veto"],c["ledger_fill"]),(2,1,1,0))

    def test_archive_reconstructs_hashes_without_lookahead_and_rejects_mutation(self):
        source = "Gate · cierres 5 min"
        bars = [[self.start+300*i,float(i+1),self.start+300*i+1] for i in range(4)]
        t = dict(market=self.key,input_hash=bar_hash(self.key,source,bars[:3]),
                 submitted_utc=stamp(self.start+899),received_utc=stamp(self.start+900))
        e = dict(at_utc=stamp(self.start+905),observed_hash=bar_hash(self.key,source,bars))
        data = reconstruct_change(None,t,e,source,bars)
        self.assertFalse(data["scanner_input_already_known_at_receipt"])
        t["received_utc"] = stamp(self.start+903)
        self.assertTrue(reconstruct_change(None,t,e,source,bars)["scanner_input_already_known_at_receipt"])
        bars[-1][1] += .1
        self.assertIsNone(reconstruct_change(None,t,e,source,bars))
