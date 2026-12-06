from contextlib import closing
from pathlib import Path
import hashlib,json,sqlite3,tempfile,unittest

from agents.role_advisory import connect
from agents.role_checks import VERSION, exercise
from agents.role_inference import assignment, encode
from scripts.verify_role_coverage import audit


class CoverageAudit(unittest.TestCase):
    def test_selects_verified_protocol_and_reconciles_wrong_and_right_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=encode(dict(status="funcional",metrics={"n":1},source="registro",summary="Observado"))
            fingerprint=hashlib.sha256(source.encode()).hexdigest()
            model=assignment(1)["model"]
            sample=exercise(1,source,fingerprint); right=sample["expected"]
            wrong=next(k for k in sample["choices"] if k!=right)
            with closing(sqlite3.connect(root/"agents.sqlite3")) as registry,registry:
                registry.executescript("CREATE TABLE roles(id,suspended);CREATE TABLE reviews(role,cycle,output);")
                registry.executemany("INSERT INTO roles VALUES(?,0)",[(i,) for i in range(1,41)])
                registry.execute("INSERT INTO reviews VALUES(1,'202',?)",(source,))
            with closing(connect(root)) as db,db:
                db.execute("INSERT INTO cohorts(cycle,source_at,captured,protocol) VALUES('201','2026-12-06',100,'free-prose')")
                db.execute("INSERT INTO cohorts(cycle,source_at,captured,protocol) VALUES('202','2026-12-06',100,?)",(VERSION,))
                db.execute("""INSERT INTO role_receipts(cycle,role,fingerprint,source_json,source_at,source_status,
                    requested_model,actual_model,state,summary,started,finished,check_version,model_choice,grounding)
                    VALUES('202',1,?,?,'2026-12-06','funcional',?,?,'completed',?,2,3,?,?,'supported')""",
                    (fingerprint,source,model,model,sample["choices"][right],VERSION,right))
                for moment,choice,correct in ((1,wrong,0),(2,right,1)):
                    db.execute("INSERT INTO role_choices VALUES('202',1,?,?,?,?,?,?,?,?,?)",
                        (moment,VERSION,sample["question"],encode(sample["choices"]),model,choice,right,correct,"[]"))
            report=audit(root)
            self.assertEqual((report["cycle"],report["verified"],report["incorrect_choices"]),("202",1,1))
            self.assertEqual(audit(root,"201")["verified"],0)
            self.assertFalse(any(r["complete"] for r in report["embeddings"]))
            self.assertIsNone(report["proposal_routing"]["latest_application"])
            with closing(connect(root)) as db,db:
                db.execute("UPDATE role_choices SET correct=1 WHERE started=1")
            with self.assertRaises(ValueError):audit(root)
            with closing(connect(root)) as db,db:
                db.execute("UPDATE role_choices SET correct=0 WHERE started=1")
                db.execute("UPDATE role_receipts SET actual_model='incorrecto' WHERE role=1")
            with self.assertRaises(ValueError):audit(root)
