import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from engines.quantum import adaptive_dispatch as scheduler
from engines.quantum import belenos_live


class AdaptiveDispatchTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory=Path(temp.name)
        self.db=belenos_live.connect(self.directory)
        self.addCleanup(self.db.close)
        belenos_live.initialize(self.db)

    def test_deadline_uses_only_observed_receipts(self):
        for i,elapsed in enumerate((20,40,60,500)):
            started=1000+i
            key=str(i)
            self.db.execute("INSERT INTO submissions VALUES(?,?,'completed',?,NULL)",(key,started,key))
            self.db.execute("INSERT INTO results VALUES(?, 'BTC','buy',9999,?,?,'qpu:belenos','{}','{}')",(key,started+elapsed,key))
        self.db.commit()
        budget=scheduler.latency_budget(self.db,"Quandela Cloud",1200,50)
        self.assertEqual((budget["latency_samples"],budget["recent_latency_s"],budget["recommended_min_remaining_s"]),(3,60,75))
        self.assertEqual(scheduler.latency_budget(self.db,"Quandela Cloud",999999,50)["recommended_min_remaining_s"],50)
        self.assertEqual(scheduler.latency_budget(self.db,"Quandela Cloud",2000,50)["recommended_min_remaining_s"],240)

    def test_separates_empty_journal_from_short_lived_offers(self):
        self.assertEqual(scheduler.health(self.directory,"IQM Resonance",100)["status"],"no_market_input")
        self.db.execute("INSERT INTO opportunities VALUES('sample','BTC','buy',99,145,'{}')")
        self.db.commit()
        row=scheduler.health(self.directory,"IQM Resonance",100,strict=True)
        self.assertEqual((row["status"],row["current_offers"],row["eligible_offers"]),("deadline",1,0))
        self.assertEqual(scheduler.health(self.directory,"IQM Resonance",146)["status"],"no_market_input")
