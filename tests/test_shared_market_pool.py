from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend import cooperative_compute as work, pool_resources as pool


class SharedMarketPool(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.now = 1800000000
        clock = patch.object(work.queue.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def payload(self, asset="BTC", values=(11,-5,12), end=None):
        return dict(instrument=asset, source=f"Kraken OHLC, {asset}/CHF, 5 min",
                    end=self.now if end is None else end, returns_bp=list(values))

    def test_job_fits_the_exact_workers_budget_and_retries_preserve_identity(self):
        p = self.payload()
        profile = dict(input_token_budget=len(pool.forecast_prompt(p).encode()) + pool.TEMPLATE_RESERVE,
                       max_prompt_bytes=4096)
        with closing(work.queue.connect(self.directory)) as db, db:
            pool.offer_forecast(db, work.POOL, [p], self.now)
            pool.offer_forecast(db, work.POOL, [p], self.now)
            work.queue.enqueue(db, work.POOL, work.KIND, dict(p, private_field="never on wire"))
            work.queue.enqueue(db, "private-account", "analysis", {"personal":"never served"})
        small = dict(profile, input_token_budget=profile["input_token_budget"]-1)
        a = work.claim_public(self.directory, "volunteer-a", small)
        self.assertEqual((a["kind"],a["payload"]), (work.KIND, {"returns_bp":p["returns_bp"]}))
        self.assertEqual(a,work.claim_public(self.directory, "volunteer-a", small))
        self.assertIsNone(work.claim_public(self.directory, "volunteer-web", {}))
        b = work.claim_public(self.directory, "volunteer-b", profile)
        self.assertEqual(b["kind"],pool.DIRECTION)
        self.assertEqual(b["payload"], {"prompt":pool.forecast_prompt(p)})
        with self.assertRaises(work.Denied):
            work.complete_public(self.directory,"volunteer-a",b["id"],b["token"],{"direction":"UP"})
        work.revoke_public(self.directory, "volunteer-b")
        c = work.claim_public(self.directory,"volunteer-c",profile)
        self.assertNotEqual(c["token"],b["token"])
        with self.assertRaises(work.Denied):
            work.complete_public(self.directory,"volunteer-b",b["id"],b["token"],{"direction":"UP"})
        for _ in range(2):
            self.assertTrue(work.complete_public(self.directory,"volunteer-c",c["id"],c["token"],{"direction":"UP"})["accepted"])
        self.assertEqual(pool.snapshot(self.directory,self.now)["forecast_receipts"],1)

    def test_receipts_produce_one_aligned_cpu_batch_and_score_only_a_future_market(self):
        start=self.now
        prior=self.payload()
        with closing(work.queue.connect(self.directory)) as db, db:
            pool.offer_forecast(db,work.POOL,[prior],self.now)
        f = work.claim_public(self.directory,"volunteer-x",dict(input_token_budget=1000,max_prompt_bytes=1000))
        work.complete_public(self.directory,"volunteer-x",f["id"],f["token"],{"direction":"UP"})
        for p in [prior, self.payload("ETH",(2,-3,8))]:
            work.queue.submit(self.directory,work.POOL,work.KIND,p)
        self.now += work.HANDOFF
        self.assertTrue(work.complete_on_hp(self.directory))
        self.assertTrue(work.complete_on_hp(self.directory))
        self.now = start+190
        pool.refresh(self.directory,self.now)
        stats=pool.snapshot(self.directory,self.now)
        self.assertEqual((stats["cpu_batches"],stats["latest_cpu"]["markets"],len(stats["latest_cpu"]["pairs"])),(1,2,1))
        self.assertEqual(stats["scored"],0)
        self.now = start+300
        work.queue.submit(self.directory,work.POOL,work.KIND,self.payload(values=(-5,12,-15)))
        self.now += work.HANDOFF
        work.complete_on_hp(self.directory)
        for _ in range(2):
            pool.refresh(self.directory,self.now)
        stats=pool.snapshot(self.directory,self.now)
        self.assertEqual((stats["scored"],stats["correct"],stats["persistence_correct"],stats["flat_correct"]),(1,0,0,0))
        self.assertEqual(stats["cpu_batches"],1)

    def test_assistant_reads_stored_pool_metrics_for_an_explicit_question(self):
        from engines.inference import central_engine
        with patch.object(central_engine, "ask", return_value={"text":"ok"}) as ask, \
             patch("agents.role_advisory.request_chat_roles"), patch.object(central_engine.vector_memory,"remember"):
            result = central_engine.respond(self.directory,"test-owner","¿Cuál es el cómputo compartido?")
        self.assertEqual(result["text"],"ok")
        comments = [m["content"] for m in ask.call_args.args[0]]
        self.assertTrue(any("Mediciones fechadas" in message and '"cpu_batches":0' in message for message in comments))
        self.assertFalse((self.directory/"paper_v2.sqlite3").exists())

    def test_four_markets_with_flat_series_do_not_invent_a_correlation(self):
        report=pool.risk_batch(dict(BTC=[1,1,1],USD=[2,2,2],ETH=[1,2,3],EUR=[-1,-2,-3]))
        self.assertEqual(len(report["pairs"]),1)
        self.assertEqual(report["pairs"][0]["correlation"],-1)
        self.assertEqual(report["intervals"],3)
