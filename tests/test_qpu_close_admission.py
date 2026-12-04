import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from market_replay.qpu_close_admission import DOCS, END, PROTOCOL_SHA256, START, admission, evaluate
from paper_trading.v2_market import stamp


def job(i,start,latency):
    return dict(job_id=str(i),created=start,completed=start+latency if latency is not None else None)


class CloseAdmission(unittest.TestCase):
    def test_protocol_is_bound_to_original_text(self):
        body = (DOCS / "PROTOCOLO_ADMISION_CIERRE_IBM.md").read_text(encoding="utf-8").encode()
        self.assertEqual(hashlib.sha256(body).hexdigest(), PROTOCOL_SHA256)

    def test_excludes_received_at_submission_future_pending_and_nonpositive(self):
        history = [job(i,10*i,2) for i in range(4)]
        history += [job("same",90,10),job("future",84,21),job("pending",33,None),job("invalid",70,0)]
        r = admission(history,100,101)
        self.assertEqual(r["previous_jobs"],["0","1","2","3"])
        self.assertIsNone(r["estimated_latency_s"])
        self.assertFalse(r["defer_at_close"])

    def test_percentile_looks_at_last_twenty_receipts_and_uses_strict_margin(self):
        history = [job(i,1000+i*100,i+1) for i in range(20)]
        history.append(job("older_slow",0,900))
        r = admission(history,3100,3118)
        self.assertEqual(r["previous_count"],20)
        self.assertNotIn("older_slow",r["previous_jobs"])
        self.assertEqual(r["estimated_latency_s"],18)
        self.assertTrue(r["defer_at_close"])
        self.assertFalse(r["defer_at_nominal_deadline"])
        self.assertTrue(admission(history,3100,3088)["defer_at_nominal_deadline"])

    def test_jobs_received_after_the_evaluation_cutoff_have_no_measured_latency_or_charge(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with closing(sqlite3.connect(path / "qpu-evidence.sqlite3")) as db,db:
                db.execute("CREATE TABLE jobs(job_id,created,completed,status,specs,used_seconds)")
                s = {"last_close_utc":stamp(END-330)}
                def insert(tag, start, end, assets):
                    db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)",
                               (tag,start,end,"completed",json.dumps(dict.fromkeys(assets,s)),100))
                for i in range(5):
                    insert(str(i),START-1000+i*50,START-996+i*50,["ETH"])
                insert("weekly",START+20,START+25,["__strategic_portfolio__"])
                insert("future",END-1,END,["ETH"])
            with patch("market_replay.qpu_close_admission.receipt_trace",return_value={"traces":[]}):
                result = evaluate(path)
            row, = result["jobs"]
            self.assertEqual(result["excluded_weekly"],1)
            self.assertEqual(row["estimated_latency_s"],4)
            self.assertIsNone(row["actual_latency_s"])
            self.assertIsNone(row["used_qpu_s"])
            self.assertEqual(result["historical"]["jobs_with_quota"],0)
