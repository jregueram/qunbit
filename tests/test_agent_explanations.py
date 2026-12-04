from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from agents.analysts import news, predict
from agents.evidence import financial_inputs
from agents.research import financial, macro
from agents.registry import Registry
from agents.sources import SourceCache
from agents.venues import observed, parse
from tests.test_agents_v2 import tick


NOW = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)


class ResearchEvidence(unittest.TestCase):
    def test_expiry_changes_rates_and_forward_or_missing_inputs_do_not_leak(self):
        source = financial_inputs(tick(NOW), NOW.isoformat())["fx"].data
        fresh = dict(
            source,
            rows=[
                (
                    (NOW.date() - timedelta(days=22 - i)).isoformat(),
                    1 + 0.001 * i,
                    1 + 0.002 * i,
                )
                for i in range(22)
            ],
            cutoff=NOW.isoformat(),
            policy={
                "fed_rate": [{"date": "2026-12-03", "value": 4.3}],
                "ecb_rate": [{"date": "2026-12-03", "value": 2.5}],
            },
        )
        _, ok = macro(fresh)
        self.assertAlmostEqual(ok["usd_eur_spread_pp"], 1.8)
        self.assertEqual(len(ok["referencias"]), 3)
        future = deepcopy(fresh)
        future["policy"]["fed_rate"].append({"date": "2026-12-05", "value": 95})
        self.assertEqual(ok, macro(future)[1])
        stale = deepcopy(fresh)
        stale["policy"]["ecb_rate"][0]["date"] = "2026-10-01"
        self.assertIsNone(macro(stale)[1]["usd_eur_spread_pp"])
        self.assertIn("Abstención", macro(stale)[1]["dictamen"])
        self.assertIn("Falta", macro(dict(fresh, policy={}))[1]["dictamen"])

    def test_financial_annual_comparison_network_activity_and_accounting_conflict(self):
        doc = dict(
            issuer="Apple Inc.",
            accession="0000320193-25-000079",
            period_end="2025-09-27",
            filed="2025-10-31",
            Revenues=100,
            NetIncomeLoss=10,
            Assets=200,
            Liabilities=100,
            StockholdersEquity=100,
        )
        current = dict(
            doc,
            accession="0000320193-26-000079",
            period_end="2026-09-26",
            filed="2026-10-30",
            Revenues=120,
            NetIncomeLoss=24,
            comparators=[doc],
            cutoff=NOW.isoformat(),
            networks={
                "BTC": [
                    dict(
                        date=(NOW.date() - timedelta(days=14 - i)).isoformat(),
                        transactions=100 + i,
                        active_addresses=500 + i,
                    )
                    for i in range(14)
                ]
            },
        )
        _, out = financial(current)
        self.assertAlmostEqual(out["revenue_yoy"], 0.2)
        self.assertAlmostEqual(out["margin_change_pp"], 10)
        self.assertIn("mejoraron", out["dictamen"])
        self.assertGreater(out["network_activity"]["BTC"]["transactions"]["change"], 0)
        self.assertEqual(len(out["referencias"]), 3)
        bad = financial(dict(current, Liabilities=90))[1]
        self.assertIn("no concilia", bad["dictamen"])
        future = deepcopy(current)
        future["comparators"].append(
            dict(doc, period_end="2027-01-01", filed="2027-03-15", Revenues=9000)
        )
        future["networks"]["BTC"].append(
            dict(date="2026-12-05", transactions=9000, active_addresses=9000)
        )
        self.assertEqual(out, financial(future)[1])
        stale = financial(dict(current, cutoff="2028-04-04"))[1]
        self.assertIn("Abstención", stale["dictamen"])
        self.assertEqual(stale["network_activity"]["BTC"]["lectura"], "Desactualizada")

    def test_publisher_dedup_independent_coverage_disagreement_and_capture_age(self):
        stamp = NOW.isoformat()

        def story(url, title):
            return dict(
                title=title, url=url, published=stamp, received_at=stamp, fresh=True
            )

        official = story(
            "https://www.federalreserve.gov/releases/1",
            "Federal Reserve raises interest rates after committee inflation review",
        )
        bbc = story(
            "https://www.bbc.com/news/1",
            "Federal Reserve raises interest rates after committee inflation review",
        )
        _, same = news([official, bbc, dict(bbc, url=bbc["url"] + "?utm=q")])
        self.assertEqual(
            (same["count"], same["independent_desks"], same["deduplicated"]), (2, 2, 1)
        )
        self.assertEqual(len(same["paired_coverage"]), 1)
        self.assertEqual(same["contradictions"], 0)
        _, opposed = news(
            [official, dict(bbc, title=bbc["title"].replace("raises", "cuts"))]
        )
        self.assertEqual(opposed["contradictions"], 1)
        self.assertIn("Abstención", opposed["dictamen"])
        self.assertEqual(len(opposed["referencias"]), 2)
        _, expired = news(
            [dict(official, published=(NOW - timedelta(days=10)).isoformat())]
        )
        self.assertIn("Abstención", expired["dictamen"])

    def test_changed_observation_only_prequential_model_and_raw_role_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Registry(Path(tmp) / "agents.sqlite3")
            before = registry.cycle(tick(NOW), "first")["opinions"]
            clone = tick(NOW + timedelta(seconds=5))
            second = registry.cycle(clone, "another-book")["opinions"]
            self.assertEqual(before[6]["metrics"], second[6]["metrics"])
            clone["history"]["EUR"].append(0.96)
            third = registry.cycle(clone, "new-price")["opinions"]
            self.assertEqual(third[6]["metrics"]["updates"], 1)
            self.assertEqual(third[6]["metrics"]["empirical_brier"], 0.25)
            _, running = predict(
                dict(
                    updates=40,
                    asof=NOW.isoformat(),
                    probability=0.52,
                    squared_error=11,
                    baseline_squared_error=10,
                    comparable_labels=40,
                )
            )
            self.assertIn("supera", running["dictamen"])
            for role in registry.list():
                with self.subTest(role=role["id"]):
                    e = role["explanation"]
                    self.assertTrue(
                        e["resumen"]
                        and e["influencia"]
                        and e["fuente"]
                        and e["interpretacion"]
                    )
                    self.assertTrue(e["evidencia"], role["last_result"])
                    self.assertTrue(
                        all(
                            x["etiqueta"] and isinstance(x["valor"], str)
                            for x in e["evidencia"]
                        )
                    )
                    self.assertTrue(e["fecha_informe"])
            self.assertEqual(
                registry.list()[5]["explanation"]["fecha_datos"],
                clone["books"]["EUR"]["bid_at"],
            )
            registry.suspend(7, True)
            self.assertIn("suspendido", registry.list()[6]["explanation"]["calidad"])

    def test_observed_route_conversion_skew_and_closed_failed_sources(self):
        t = NOW.timestamp()
        source = "Kraken"
        books = {
            "BTC": dict(
                bid=49700,
                ask=49800,
                age_s=1,
                ask_at=NOW.isoformat(),
                bid_at=NOW.isoformat(),
            ),
            "EUR": dict(
                bid=0.91,
                ask=0.92,
                age_s=1,
                ask_at=NOW.isoformat(),
                bid_at=NOW.isoformat(),
            ),
        }
        record = dict(
            data=parse(
                b'{"bids":[["54000","2"]],"asks":[["54010","2"]],"timestamp":"1796378400"}'
            ),
            timestamp=t,
        )
        record["data"]["at"] = t - 1
        routes = observed(books, source, record, NOW.isoformat())
        self.assertEqual(len(routes), 2)
        self.assertAlmostEqual(routes[1]["bid"], 54000 * 0.91)
        self.assertAlmostEqual(routes[1]["ask"], 54010 * 0.92)
        record["data"]["at"] = t - 16
        self.assertEqual(len(observed(books, source, record, NOW.isoformat())), 1)
        with tempfile.TemporaryDirectory() as tmp:

            def unavailable(*_):
                raise OSError("offline")

            cache = SourceCache(Path(tmp) / "public.json", unavailable)
            cache.refresh()
            self.assertIn("news", cache.failures)
            cache.close()
            cache.schedule()
            self.assertIsNone(cache.thread)
