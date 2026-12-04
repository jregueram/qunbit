from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agents.analysts import FUNCTIONS
from agents.registry import Registry, analyze
from agents.evidence import Evidence, financial_inputs
from agents.sources import NEWS_MAX_AGE_S, SourceCache, headlines, news_view


def tick(clock=None):
    at = (clock or datetime(2026, 12, 4, tzinfo=timezone.utc)).isoformat()
    return dict(
        mode="paper",
        source="fixture sintética identificada",
        asof=at,
        cycle=1,
        cash_chf=100.0,
        equity_chf=120.0,
        balances=[
            dict(asset="CHF", quantity=100.0, price_chf=1, value_chf=100.0),
            dict(asset="BTC", quantity=2.0, price_chf=10, value_chf=20.0),
        ],
        halted=False,
        orders=[],
        history={"EUR": [0.91, 0.92, 0.93], "BTC": [11.0, 10.4, 10.0]},
        books={
            "EUR": dict(bid=0.929, ask=0.931, bid_at=at, age_s=0.13),
            "BTC": dict(bid=9.9, ask=10.1, bid_at=at, age_s=0.85),
        },
    )


def other_evidence(original):
    out = {k: Evidence(deepcopy(v.data), v.kind, v.source) for k, v in original.items()}
    change = lambda k: out[k].data
    change("market")["history"]["BTC"] = [10.0, 10.4, 11.0]
    change("financial")["Revenues"] *= 2
    change("news").append(
        {
            "title": "War and crisis raise risks",
            "url": "https://example.test/a",
            "published": "2026-12-03T00:00:00Z",
        }
    )
    for i, r in enumerate(change("fx")["rows"][-40:]):
        change("fx")["rows"][i - 40] = (r[0], r[1] + 0.09 * (i % 3), r[2] * 1.01**i)
    change("model").update(
        asof="2027-01-01", updates=3, bias=0.1, probability=0.52, squared_error=0.8
    )
    change("books")["EUR"].update(ask=0.97, age_s=80.0)
    change("account").update(cash_chf=200.0, equity_chf=230.0, halted=True)
    change("account")["balances"][1].update(quantity=3.0, value_chf=30.0)
    change("orders").append(
        {"status": "filled", "at": "2026-12-03", "fee_chf": 0.2, "gross_chf": 41.2}
    )
    change("venues").append(dict(asset="BTC", venue="Segunda sede de prueba", ask=30.0, bid=19.9, fee=.001))
    l = change("league")
    l["candidates"][0]["validation_score"] = 9.0
    l["weights"][0]["q"] = [10.0, 30.0]
    l["holdout_result"]["net_return"] = -0.5
    change("policy")["live_authority"] = True
    change("health")["free"] += 1024**3
    change("storage")["reviews"] += 1
    change("performance")["last_cycle_ms"] = 2754.0
    change("queue").append(
        {
            "status": "queued",
            "available": 1,
            "now": 2,
            "expires": 3,
            "id": "retry",
            "budget_chf": 0,
        }
    )
    change("replica")["replica_hash"] = "damaged"
    change("recovery")["verified"] = False
    return out


class AgentCoverage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.registry = Registry(self.directory / "agents.sqlite3")

    def test_every_agent_requires_its_evidence_and_reacts_to_it(self):
        from agents.evidence import local_ops, model_evidence

        state = tick()
        with closing(sqlite3.connect(self.registry.path)) as db, db:
            data = financial_inputs(state, state["asof"])
            data.update(local_ops(db, self.registry.path, state))
            data.update(self.registry._replicate(db, set(FUNCTIONS)))
            data["model"] = Evidence(
                model_evidence(db, state, True), "simulación", "EUR fixture"
            )
        changed = other_evidence(data)
        self.assertEqual(set(FUNCTIONS), set(range(1, 41)))
        for i, (inputs, _) in FUNCTIONS.items():
            with self.subTest(role=i):
                initial = analyze(i, data)
                other = analyze(i, changed)
                self.assertEqual(initial["status"], "funcional", initial)
                self.assertEqual(other["status"], "funcional", other)
                self.assertNotEqual(initial["metrics"], other["metrics"])
                for key in inputs:
                    cut = {k: v for k, v in data.items() if k != key}
                    self.assertEqual(analyze(i, cut)["status"], "sin datos")
        self.assertFalse(analyze(12, changed)["metrics"]["reconciled"])
        self.assertTrue(analyze(13, changed)["metrics"]["veto"])
        self.assertFalse(analyze(39, changed)["metrics"]["matched"])

    def test_40_automatic_reports_survive_race_restart_and_suspension(self):
        st = tick()
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: self.registry.cycle(st, "same"), range(5)))
        rows = self.registry.list()
        self.assertTrue(
            all(
                x["runs"] == 1
                and x["status"] == "funcional"
                and x["last_cycle"] == "same"
                for x in rows
            )
        )
        self.assertEqual(self.registry.signals("same"), {"BTC": "sell", "EUR": "buy"})
        other = Registry(self.registry.path)
        self.assertEqual(rows, other.list())
        other.suspend(1, True)
        self.assertEqual(other.signals("same"), {})
        other.cycle(st, "next")
        self.assertEqual(other.list()[0]["runs"], 1)
        self.assertEqual(other.list()[1]["runs"], 2)
        self.assertTrue(other.list()[39]["last_result"]["metrics"]["verified"])

    def test_delayed_label_and_no_relearning_same_observation(self):
        now = datetime.now(timezone.utc)
        self.registry.cycle(tick(now), "a")
        st = tick(now + timedelta(seconds=30))
        st["history"]["EUR"].append(0.96)
        second = self.registry.cycle(st, "b")["opinions"]
        self.assertEqual(second[32]["metrics"]["last_label"], 1)
        self.assertGreater(second[6]["metrics"]["probability"], 0.5)
        self.assertAlmostEqual(second[30]["metrics"]["mean_brier"], 0.25)
        third = self.registry.cycle(st, "c")["opinions"]
        self.assertEqual(third[32]["metrics"], second[32]["metrics"])
        self.registry.suspend(32, True)
        fourth = self.registry.cycle(tick(now + timedelta(seconds=55)), "d")["opinions"]
        self.assertEqual(fourth[6]["metrics"]["updates"], 1)

    def test_restore_detects_damaged_replica(self):
        self.registry.cycle(tick(), "original")
        with closing(sqlite3.connect(self.registry.replica)) as db, db:
            db.execute("UPDATE manifest SET digest='damaged' WHERE seq=0")
        reports = self.registry.cycle(tick(), "next")["opinions"]
        self.assertFalse(reports[40]["metrics"]["verified"])

    def test_public_news_filter_and_unavailable_transport(self):
        bulletin = b"<rss><channel><item><link>https://www.ecb.europa.eu/sample</link><title> Monetary  policy </title><pubDate>Wed, 02 Dec 2026 10:00:00 +0100</pubDate></item></channel></rss>"
        self.assertEqual(headlines(bulletin)[0]["title"], "Monetary policy")
        with self.assertRaises(ValueError):
            headlines(bulletin.replace(b"www.ecb.europa.eu", b"example.test"))

        def unavailable(*args):
            raise OSError("offline")

        cache = SourceCache(self.directory / "cache.json", unavailable)
        cache.refresh()
        self.assertEqual(cache.records, {})
        expected = self.registry.cycle(tick(), "archive")["opinions"]
        self.assertTrue(expected[2]["metrics"]["net_margin"] > 0)
        self.assertIn("SEC", expected[2]["source"])

    def test_news_capture_age_publication_date_and_archive(self):
        now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        article = dict(
            title="Boletín",
            url="https://www.ecb.europa.eu/test",
            published=(now - timedelta(days=2)).isoformat(),
        )
        future = dict(
            article,
            url="https://www.ecb.europa.eu/futuro",
            published=(now + timedelta(seconds=1)).isoformat(),
        )
        record = {"timestamp": now.timestamp(), "data": [future, article, article]}
        fresh = news_view(record, now.timestamp())
        self.assertTrue(fresh["fresh"])
        self.assertEqual(fresh["age_s"], 0)
        self.assertEqual(len(fresh["items"]), 1)
        self.assertEqual(fresh["items"][0]["received_at"], now.isoformat())
        self.assertEqual(fresh["items"][0]["published_at"], article["published"])
        self.assertTrue(
            news_view(record, now.timestamp() + NEWS_MAX_AGE_S - 1)["fresh"]
        )
        stale = news_view(record, now.timestamp() + NEWS_MAX_AGE_S)
        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["status"], "stale")
        for rec in (
            None,
            dict(record, timestamp=float("nan")),
            dict(record, data=[future]),
        ):
            archive = news_view(rec, now.timestamp())
            self.assertEqual(archive["status"], "archive")
            self.assertIsNotNone(archive["archived_at"])
            self.assertIsNone(archive["received_at"])
            self.assertFalse(archive["fresh"])
            self.assertTrue(all(i["received_at"] is None for i in archive["items"]))
        no_future = self.registry.news(now=0)
        self.assertEqual(no_future["status"], "unavailable")
        self.assertEqual(no_future["items"], [])
