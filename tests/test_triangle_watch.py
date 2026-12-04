import copy
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from market_replay.triangle_watch import (
    FEE_DATE,
    FEE_SCHEDULE,
    SPAIN_CATALOG,
    STAKES,
    analyze,
    canonical,
    evaluate,
    persist,
    route_universe,
    spain_catalog,
    spain_scenario,
    replay_spain,
)


class TriangleWatchTest(unittest.TestCase):
    def setUp(self):
        names = ["AAA/CHF", "BBB/AAA", "BBB/CHF"]
        raw = {
            s: {
                "wsname": s,
                "status": "online",
                "lot_multiplier": 1,
                "costmin": ".01",
                "ordermin": ".01",
                "cost_decimals": 8,
                "lot_decimals": 8,
            }
            for s in names
        }
        raw["IGN/OFF"] = dict(raw[names[0]], wsname="IGN/CHF", status="cancel_only")
        self.pairs, self.paths = route_universe(raw)
        self.path = next(p for p in self.paths if p["currencies"][1] == "AAA")
        self.first = self.batch(100)
        self.second = self.batch(102)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "audit.sqlite3"

    def batch(self, at):
        books = {}
        for s in self.pairs:
            price = "2" if s == "BBB/CHF" else "1"
            books[s] = {
                "bid": price,
                "ask": price,
                "bid_size": "20000",
                "ask_size": "20000",
                "bid_at": at,
                "ask_at": at,
                "received_at": at + 0.08,
            }
        return {"start": at - 0.5, "at": at + 0.1, "books": books}

    def report(self, first=None, second=None):
        a, b = first or self.first, second or self.second
        summary, _ = analyze(self.pairs, self.paths, a, b)
        return {
            "catalog_pairs": self.pairs,
            "routes": self.paths,
            "first": a,
            "second": b,
            "summary": summary,
        }

    def test_pair_minimum_depth_rounding_bid_ask_and_all_fees(self):
        self.assertEqual(len(self.paths), 2)
        r, reason = evaluate(self.path, self.pairs, self.first, 100)
        self.assertIsNone(reason)
        self.assertEqual([x["side"] for x in r["legs"]], ["buy", "buy", "sell"])
        theoretical = 100 * 2 * D(".9995") * D(".996") / (D("1.0005") * D("1.004")) ** 2
        self.assertLessEqual(D(r["end_chf"]), theoretical)
        self.assertLess(theoretical - D(r["end_chf"]), D(".02"))
        self.first["books"]["AAA/CHF"]["ask_size"] = "1"
        self.assertEqual(
            evaluate(self.path, self.pairs, self.first, 100)[1],
            "profundidad_insuficiente",
        )
        self.pairs["AAA/CHF"]["minimum"] = "100"
        self.assertEqual(
            evaluate(self.path, self.pairs, self.first, 100)[1], "minimo_de_plaza"
        )

    def test_double_observation_must_have_new_complete_fresh_books(self):
        sym = "BBB/AAA"
        for label, field, expected in [
            ("stale", "both", 90),
            ("future", "both", 103),
            ("unchanged", "both", 100),
            ("old_receive", "received_at", 100),
        ]:
            with self.subTest(case=label):
                batch = copy.deepcopy(self.second)
                for k in ("bid_at", "ask_at") if field == "both" else (field,):
                    batch["books"][sym][k] = expected
                summary, candidates = analyze(self.pairs, self.paths, self.first, batch)
                self.assertEqual((summary["confirmed_complete"], candidates), (0, []))
        del self.second["books"][sym]
        self.assertEqual(self.report()["summary"]["both_with_depth"], 0)
        self.second["start"] = self.first["at"]
        with self.assertRaises(ValueError):
            self.report()

    def test_two_positive_total_margins_can_fail_if_worst_legs_are_mixed(self):
        self.first["books"]["BBB/CHF"].update(bid="1.02", ask="1.02")
        self.second["books"]["AAA/CHF"].update(bid="2", ask="2")
        self.second["books"]["BBB/CHF"].update(bid="2.04", ask="2.04")
        a, _ = evaluate(self.path, self.pairs, self.first, 100)
        b, _ = evaluate(self.path, self.pairs, self.second, 100)
        self.assertGreater(min(D(a["margin_chf"]), D(b["margin_chf"])), 0)
        report = self.report()["summary"]
        self.assertEqual(report["positive_routes_sizes"], 0)
        self.assertEqual(
            report["reasons"]["margen_no_resiste_peor_pierna"], len(STAKES)
        )

    def test_journal_one_credit_after_replay_restarts_and_same_liquidity(self):
        evidence = self.report()
        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda _: persist(self.db, evidence), range(2)))
        self.assertEqual(receipts[0], receipts[1])
        self.assertGreater(D(receipts[0]["credit_paper_chf"]), 0)
        later = self.report(self.batch(105), self.batch(108))
        second = persist(self.db, later)
        self.assertEqual(D(second["credit_paper_chf"]), 0)
        self.assertEqual(second["balance_paper_chf"], receipts[0]["balance_paper_chf"])
        later["summary"]["positive_routes_sizes"] = 1000
        with self.assertRaises(ValueError):
            persist(self.db, later)

    def test_first_public_receipt_replays_from_books_and_kraken_minima(self):
        j = json.loads(
            (
                Path(__file__).resolve().parents[1] / "docs/TRIANGLE_FORWARD_FIRST.json"
            ).read_text()
        )
        e = j["evidence"]
        sha = hashlib.sha256(canonical(e)).hexdigest()
        self.assertEqual(sha, j["journal"]["receipt_sha256"])
        result = persist(self.db, e)
        self.assertEqual(result, j["journal"])
        self.assertEqual(
            (result["routes"], result["route_sizes"], result["confirmed_complete"]),
            (32, 96, 4),
        )
        self.assertEqual(
            (result["positive_routes_sizes"], D(result["balance_paper_chf"])),
            (0, 10000),
        )

    def test_single_process_and_clean_stop(self):
        from market_replay.triangle_watch import main

        args = ["triangle_watch", "--db", str(self.db), "--interval", "60"]

        def verify_running(_, stop):
            self.assertTrue((stop.parent / "observer.pid").exists())
            with self.assertRaises(RuntimeError):
                main()
            with patch.object(sys, "argv", [*args, "--stop"]):
                main()
            self.assertTrue(stop.exists())

        with (
            patch.object(sys, "argv", args),
            patch("market_replay.triangle_watch.watch", verify_running),
        ):
            main()
        self.assertFalse(
            (self.db.with_name(self.db.name + ".run") / "observer.pid").exists()
        )

    def regional_fixture(self):
        names = ["USD/CHF", "EUR/USD", "EUR/CHF", "BTC/CHF", "BTC/USD", "USDT/CHF",
                 "USDT/USD", "NEW/CHF", "NEW/USD"]
        rows = {s: {"wsname": s, "status": "online", "lot_multiplier": 1,
                    "ordermin": ".01", "costmin": ".01", "lot_decimals": 8, "cost_decimals": 8}
                for s in names}
        self.pairs, self.paths = route_universe(rows)
        with patch("market_replay.triangle_watch.catalogue", return_value={
            k: v for k, v in rows.items() if not k.startswith("USDT/")}), patch("time.time", return_value=99):
            catalog = spain_catalog(1)
        self.first, self.second = self.batch(100), self.batch(102)
        for b in (self.first, self.second):
            b["books"]["EUR/CHF"].update(bid="1.01", ask="1.01")
        return catalog, self.report()

    def test_spain_replays_own_taker_rates_without_crediting_a_global_wallet(self):
        catalog, e = self.regional_fixture()
        region = spain_scenario(catalog, e)
        fees = region["fees_bp"]
        self.assertEqual((fees["BTC/CHF"], fees["EUR/USD"]), (80, 20))
        self.assertNotIn("USDT/USD", fees)
        self.assertNotIn("NEW/USD", fees)
        self.assertEqual(region["summary"]["positive_routes_sizes"], 3)
        self.assertEqual(e["summary"]["positive_routes_sizes"], 0)
        orig = persist(self.db, e)
        key = hashlib.sha256(canonical(e)).hexdigest()
        self.assertEqual(key, orig["receipt_sha256"])
        compound = {"result": region, "catalog": catalog}
        self.assertEqual(persist(self.db, e, spain=compound), orig)
        self.assertEqual(persist(self.db, e, spain=compound), orig)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT id,positive FROM spain_scenarios").fetchall(), [(key, 1)])
            self.assertEqual(db.execute("SELECT count(*) FROM credits").fetchone()[0], 0)
        # A regional positive preserves its original, independently verifiable books.
        later = self.report(self.batch(9 * 86400), self.batch(9 * 86400 + 2))
        persist(self.db, later)
        ref = {"cutoff_utc": "1970-01-01T00:02:00+00:00", "catalog": catalog}
        audit = replay_spain(self.db, ref)
        self.assertEqual(audit["archived_research_balance_chf"], "10000")
        self.assertEqual(audit["scenarios"]["spain_tier1"]["positive"], 3)
        compound["result"]["fees_bp"]["EUR/USD"] = 0
        with self.assertRaises(ValueError):
            persist(self.db, e, spain=compound)

    def test_missing_late_or_unknown_tariff_never_imputes_regional_opportunities(self):
        catalog, e = self.regional_fixture()
        with patch("market_replay.triangle_watch.catalogue", side_effect=TimeoutError()):
            missing = spain_catalog(1)
        self.assertEqual(spain_scenario(missing, e)["status"], "regional_catalog_unavailable")
        for timestamp in (0, self.first["start"] + 0.1):
            r = spain_scenario(dict(catalog, observed_at=timestamp), e)
            self.assertEqual(r["status"], "regional_catalog_out_of_date")
            self.assertNotIn("summary", r)
        for k, val in [("source", "invalid"), ("fee_source", "invalid"), ("fee_schedule_asof", "invalid")]:
            with self.assertRaises(ValueError):
                spain_scenario(dict(catalog, **{k: val}), e)
        self.assertEqual((catalog["source"], catalog["fee_source"], catalog["fee_schedule_asof"]),
                         (SPAIN_CATALOG, FEE_SCHEDULE, FEE_DATE))

    def test_published_spanish_observation_and_archived_books_replay_offline(self):
        docs = Path(__file__).resolve().parents[1] / "docs"
        receipt = json.loads((docs / "TRIANGLE_ES_FIRST.json").read_text(encoding="utf-8"))
        es, evidence = receipt["spain"], receipt["evidence"]
        self.assertEqual(hashlib.sha256(canonical(es)).hexdigest(), receipt["spain_sha256"])
        self.assertEqual(spain_scenario(es["catalog"], evidence), es["result"])
        self.assertEqual(persist(self.db, evidence, spain=es), receipt["journal"])
        ref = json.loads((docs / "TRIANGLE_ES_AUDIT.json").read_text(encoding="utf-8"))
        totals = replay_spain(docs / "TRIANGLE_ES_BOOKS.gz", ref)
        self.assertEqual(totals, ref["results"])
        self.assertEqual((totals["observations"], totals["scenarios"]["spain_tier1"]["positive"]), (66, 0))
