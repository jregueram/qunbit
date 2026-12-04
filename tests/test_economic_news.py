"""Regression coverage for the same economic news universe on screen and in agents."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from agents.evidence import document_inputs
from agents.registry import Registry


class EconomicNewsIntegration(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.registry = Registry(Path(folder.name) / "agents.sqlite")
        self.addCleanup(self.registry.close)
        self.cache = Mock()
        self.registry.source_cache = self.cache
        self.at = datetime(2024, 6, 12, 12, tzinfo=timezone.utc)
        self.captured = self.at - timedelta(minutes=5)
        self.published = self.at - timedelta(minutes=12)
        self.oil = self.article("El precio del petróleo sube por los recortes de producción", "crudo")
        self.rates = self.article("Central bank raises interest rates as inflation rises", "rates", lang="en")
        self.rates_es = "El banco central sube los tipos de interés ante la inflación"
        self.registry.spanish.entries[self.rates["title"]] = self.rates_es
        self.registry.spanish.retry_after = float("inf")

    def article(self, title, slug, lang="es"):
        return dict(title=title, url="https://www.bbc.com/news/" + slug, language=lang,
                    summary="", published_at=self.published.isoformat(),
                    thumbnail="https://ichef.bbci.co.uk/news/800/crudo.jpg")

    def record(self, items, captured=None):
        return {"timestamp": (captured or self.captured).timestamp(), "data": items}

    def read(self, records):
        self.cache.records = records
        with patch("time.time", return_value=self.at.timestamp()):
            panel = self.registry.news_panel()
        evidence = document_inputs(self.at.isoformat(), records).get("news")
        return panel, evidence.data if evidence else []

    def test_spanish_panel_and_analysts_share_only_economic_articles(self):
        records = {
            "mundo": self.record([self.oil, self.article("Un actor gana un premio en Cannes", "cine")]),
            "editorial": self.record([self.rates, self.article("Club celebrates its football championship", "sport", lang="en")]),
        }
        panel, rows = self.read(records)
        expected = {self.oil["url"], self.rates["url"]}
        self.assertEqual({row["url"] for row in panel["items"]}, expected)
        self.assertEqual({row["url"] for row in rows}, expected)
        self.assertEqual({row["title"] for row in panel["items"]}, {self.rates_es, self.oil["title"]})
        self.assertTrue(all(row["language"] == "es" for row in panel["items"]))
        self.assertTrue(all(row["published_at"] == self.published.isoformat() for row in panel["items"]))
        self.assertTrue(all(row["published"] == self.published.isoformat() for row in rows))
        self.assertTrue(all(row["received_at"] == self.captured.isoformat() for row in rows))
        self.assertEqual({row["title"] for row in rows}, {self.oil["title"], self.rates["title"]})
        self.assertTrue(all(row["image_url"].startswith("/api/news/photo/") for row in panel["items"]))

    def test_future_publication_and_future_capture_do_not_enter_either_consumer(self):
        unpublished = dict(self.oil, published_at=(self.at + timedelta(minutes=10)).isoformat())
        records = {"mundo": self.record([unpublished]),
                   "editorial": self.record([self.rates], self.at + timedelta(minutes=1))}
        panel, rows = self.read(records)
        self.assertEqual(panel["items"], [])
        self.assertEqual(rows, [])

    def test_empty_or_non_economic_bulletins(self):
        for records in ({}, {"mundo": self.record([])}, {
                "mundo": self.record([self.article("El tenista celebra su victoria en la final", "tenis")])}):
            with self.subTest(records=records):
                panel, rows = self.read(records)
                self.assertEqual(panel["items"], [])
                self.assertEqual(rows, [])
                self.assertEqual(panel["pending_translations"], 0)

    def test_institutional_headlines_share_cutoff_deduplication_and_provenance(self):
        story = {"title": "Decisión de tipos de interés", "summary": "",
                 "language": "es", "published": self.published.isoformat(),
                 "url": "https://www.ecb.europa.eu/press/fixture"}
        fake = dict(story, url="https://example.test/press/fixture")
        too_late = dict(story, url=story["url"] + "-later",
                        captured_at=self.at.timestamp() + 1)
        unrelated = dict(story, title="Inauguración de una exposición de acuarelas",
                         url=story["url"] + "-gallery")
        panel, rows = self.read({"policy_news": self.record({"items": [story, dict(story), fake, too_late, unrelated]})})
        self.assertEqual([r["url"] for r in panel["items"]], [story["url"]])
        self.assertEqual([r["url"] for r in rows], [story["url"]])
        self.assertEqual(panel["items"][0]["source"], "Banco Central Europeo")
        self.assertEqual(rows[0]["source"], "Banco Central Europeo")
