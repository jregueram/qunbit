from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import unittest

from backend import cooperative_compute as work
from tests import test_cooperative_public_compute as fixtures


class PublicAssetBatches(unittest.TestCase):
    def setUp(self):
        self.base=fixtures.PublicCompute()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)

    def add(self, asset, candles):
        with closing(sqlite3.connect(self.base.dir/'paper_v2.sqlite3')) as db, db:
            for age,price,delay in candles:
                end=self.base.now-age
                db.execute("INSERT INTO strategy_bars VALUES(?,?,?,?,?)",
                           (asset,"Kraken OHLC en CHF",end,str(price),end+delay))

    def jobs(self):
        with closing(work.queue.connect(self.base.dir)) as db:
            return [json.loads(r[0]) for r in db.execute("SELECT payload FROM jobs ORDER BY id")]

    def test_four_different_observed_series_and_workers(self):
        for i,asset in enumerate(("ETH","EUR","USD"),2):
            self.add(asset,[(300,100,0),(0,100+i,0)])
        with ThreadPoolExecutor(max_workers=3) as threads:
            list(threads.map(lambda _:work.offer(self.base.dir,self.base.now),range(3)))
        jobs=self.jobs()
        self.assertEqual(len(jobs),4)
        by_asset={j["instrument"]:j for j in jobs}
        for i,asset in enumerate(("ETH","EUR","USD"),2):
            self.assertEqual(by_asset[asset]["returns_bp"],[i*100])
            self.assertIn(asset+"/CHF",by_asset[asset]["source"])
        claimed=[]
        for device in ("tablet","redmi"):
            job=work.claim_android(self.base.dir,"owner",device)
            result=work.summarize(job["payload"]["returns_bp"])
            accepted=work.accept_android(self.base.dir,"owner",dict(action="general_result",device_id=device,
                                         task_id=job["id"],token=job["token"],result=result))
            self.assertTrue(accepted["accepted"])
            claimed.append(job["id"])
        self.assertNotEqual(*claimed)
        self.base.now+=work.HANDOFF
        self.assertTrue(work.complete_on_hp(self.base.dir))
        self.assertTrue(work.complete_on_hp(self.base.dir))
        self.assertFalse(work.complete_on_hp(self.base.dir))

    def test_late_history_does_not_reoffer_an_observation(self):
        self.add("BTC",[(900,990,0)])
        work.offer(self.base.dir,self.base.now)
        self.assertEqual(len(self.jobs()),1)
        self.assertEqual(self.jobs()[0]["returns_bp"],[100,-99])

    def test_missing_stale_corrupt_and_future_inputs_stay_out_of_queue(self):
        self.add("ETH",[(300,100,0),(0,101,10)])
        self.add("EUR",[(1800,100,0),(1500,100,0)])
        self.add("USD",[(300,100,0),(0,"bad",0)])
        work.offer(self.base.dir,self.base.now)
        self.assertEqual([j["instrument"] for j in self.jobs()],["BTC"])
