from contextlib import closing
import unittest
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch
from learning import physical_histograms as m


class PhysicalLearning(unittest.TestCase):
    def receipt(self,at=1796269642.):
        return ("IBM","ibm_fez","abcdefghijk123456789","BTC",at,"input",
                {"probabilities":[.25]*4,"energies":[0,1,2,3],"last_close_utc":"2020-01-01T12:00:00+00:00"},
                {"00":90,"01":5,"11":5},"fixture")

    def test_histogram_changes_parameter_but_future_label_cannot_affect_prior_prediction(self):
        one=("a","IBM","BTC",100.,.4,.45,300,600,700.,1.,1.02)
        two=("b","Quandela","ETH",650.,.5,.20,900,1200,1230.,1.,1.03)
        three=("c","IBM","EUR",850.,.4,.45,900,1200,1240.,1.,1.01)
        out=m.fit([three,two,one])
        self.assertNotEqual(out["weights"]["hybrid"][2],0.)
        records={r["id"]:r for r in out["predictions"]}
        self.assertEqual(records["b"]["trained_before"],0)
        self.assertEqual(records["b"]["predictions"],{"classical":0.,"hybrid":0.})
        self.assertEqual(records["c"]["trained_before"],1)
        self.assertNotEqual(records["c"]["predictions"]["classical"],records["c"]["predictions"]["hybrid"])
        copy=("d","OPEN","BTC",101.,.4,.45,300,600,700.,1.,1.02)
        self.assertEqual(m.fit([two,one,copy])["trained_samples"],2)
        self.assertFalse(out["promoted"])

    def test_frozen_real_time_receipt_matures_once_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            available=1796269642.
            planned=(int(available)//300+1)*300
            q=self.receipt(available)
            with closing(sqlite3.connect(directory/"paper_v2.sqlite3")) as quotes, quotes:
                quotes.execute("CREATE TABLE strategy_bars(asset,closed_at,known_at,price,source)")
                quotes.executemany("INSERT INTO strategy_bars VALUES(?,?,?,?,?)",[
                    ("BTC",planned,planned+2,100.,"Kraken OHLC CHF"),
                    ("BTC",planned+300,planned+305,103.,"Kraken OHLC CHF")])
            with patch.object(m,"receipts",return_value=[q]),patch.object(m.time,"time",return_value=available+1):
                first=m.run(directory,now=available+1)
                self.assertEqual(first["trained_samples"],0)
                self.assertEqual(m.status(directory)["prospective"]["pending"],1)
                immature=m.run(directory,now=planned+304)
                self.assertEqual(immature["trained_samples"],0)
                trained=m.run(directory,now=planned+306)
                self.assertEqual(trained["trained_samples"],1)
                again=m.run(directory,now=planned+360)
                self.assertEqual(trained,again)
                report=m.status(directory)
                self.assertEqual(report["prospective"]["mature"],1)
                self.assertAlmostEqual(report["prospective"]["hybrid_mae"],.03)

    def test_unsupported_readout_and_future_circuit_rejected(self):
        receipt=list(self.receipt())
        receipt[-2]={"wrong":300}
        with self.assertRaises(ValueError):
            m.features(receipt)
        receipt=list(self.receipt())
        receipt[-3]=dict(receipt[-3],last_close_utc="2100-01-01T00:00:00+00:00")
        with self.assertRaises(ValueError):
            m.features(receipt)

    def test_fixed_gate_cannot_learn_from_late_labels_or_double_count_providers(self):
        day=86400
        with closing(sqlite3.connect(":memory:")) as db,db:
            db.executescript(m.SCHEMA)
            for i in range(20):
                entry=(i+1)*day+300
                for provider in ("A","B"):
                    ident=f"{provider}/{i}"
                    db.execute("INSERT INTO features VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                               (ident,provider,"chip","job","BTC",entry-50,"h","{}",.4,.1,100,"fixture"))
                    db.execute("INSERT INTO labels VALUES(?,?,?,?,?,?,?)",
                               (ident,entry,entry+300,entry+310,100.,102.,"fixture"))
                    db.execute("INSERT INTO live_predictions VALUES(?,?,?,?,?,?)",(ident,entry-1,"v",.01,.02,3))
                    db.execute("INSERT INTO protected_predictions VALUES(?,?,?,?,?,?)",
                               (ident,m.GUARD,entry-1,"classical",.01,0))
                    known=entry+310 if i<19 else 25*day
                    db.execute("INSERT INTO live_outcomes VALUES(?,?,?,?,?)",(ident,known,.02,.01,0.))
            prior=m.protected_gate(db,24*day)
            self.assertEqual((prior["selected"],prior["days"]),("classical",19))
            chosen=m.protected_gate(db,25*day+1)
            self.assertEqual((chosen["selected"],chosen["days"]),("hybrid",20))
            self.assertEqual(m.protected_gate(db,24*day)["selected"],"classical")
            self.assertEqual(m.protected_gate(db,30*day),chosen)

    def test_shot_precision_depends_on_count_not_financial_labels(self):
        wide,meaningful=m.shot_precision(32,.1)
        narrow,resolved=m.shot_precision(8192,.1)
        self.assertGreater(wide,narrow)
        self.assertFalse(meaningful)
        self.assertTrue(resolved)
