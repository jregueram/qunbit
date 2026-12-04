import gzip
import json
import sqlite3
import unittest
from contextlib import closing
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from market_replay.rank_forward import (
    adjudicate,
    advance,
    collect,
    create,
    liquidation_coverage,
    performance,
    report,
    selection,
)


def product(base, quote="CHF", venue="kraken", rank=10):
    key = base + quote
    return {
        "venue": venue,
        "market_id": key,
        "market_key": venue + ":" + key,
        "base": base,
        "quote": quote,
        "rank_bps": rank,
        "score_bps": rank,
        "research_signal": "buy",
        "status": "candidate",
        "source_at": 99,
        "received_at": 99,
        "expires_at": 190,
        "input_hash": base,
    }


def event(rows, now, price=10, depth=2000):
    return {
        "observed_at": now,
        "sources": {
            r["market_key"]: {
                "rules": {
                    "fee_bps": "20",
                    "quantity_step": "0.001",
                    "min_quantity": "0.001",
                    "min_quote": "0.1",
                    "observed_at": now - 0.8,
                },
                "book": {
                    "bid": str(price),
                    "ask": str(price),
                    "bid_size": str(depth),
                    "ask_size": str(depth),
                    "bid_at": now - 1,
                    "ask_at": now - 1,
                    "received_at": now - 0.1,
                },
            }
            for r in rows
        },
    }


class RankForward(unittest.TestCase):
    def test_kraken_depth_requires_evidence_of_the_selected_pair_in_both_phases(self):
        btc = dict(product("BTC"), market_key="kraken:XXBTZCHF", market_id="XXBTZCHF")
        key = btc["market_key"]
        levels = {"bids": [["10", "1", 100]], "asks": [["11", "2", 101]]}
        for phase in ("entry", "exit"):
            for keys in (("XXBTZCHF",), ("XETHZCHF",), ("XETHZCHF", "XXBTZCHF")):
                with self.subTest(phase=phase, keys=keys), patch(
                    "market_replay.episode_bbo_forward.request_json",
                    return_value={"error": [], "result": dict.fromkeys(keys, levels)},
                ) as request:
                    sample = collect({key: btc}, phase, fetch_terms=lambda row: {})["sources"][key]
                    request.assert_called_once_with("https://api.kraken.com/0/public/Depth",
                                                    {"pair": "XXBTZCHF", "count": 1})
                    if keys == ("XXBTZCHF",):
                        self.assertEqual(sample["kraken_depth_pair"], "XXBTZCHF")
                        self.assertEqual(sample["book"]["bid_at"], 100)
                    else:
                        self.assertEqual(sample, {"rules": {}, "failure": "ValueError"})

    def test_exact_published_rank_preserves_identity_and_ignores_stale_snapshot(self):
        btc = product("BTC", rank=60)
        eth = product("ETH", rank=80)
        alias = product("BTC", "USDT", "gate", rank=85)
        stale = dict(product("OLD", rank=999), expires_at=98)
        rows = [btc, eth, alias, stale]
        data = {
            "schema": 1,
            "batches": 8,
            "venues": {
                venue: {r["market_key"]: r for r in rows if r["venue"] == venue}
                for venue in ("gate", "kraken")
            },
        }
        with TemporaryDirectory() as t:
            path = Path(t) / "snapshot.gz"
            path.write_bytes(gzip.compress(json.dumps(data).encode()))
            plan, ranks = selection(path, lambda: 100)
            self.assertEqual(
                [r["market_key"] for r in plan["selection"]],
                ["gate:BTCUSDT", "kraken:ETHCHF"],
            )
            self.assertEqual(len(ranks), 2)
            self.assertEqual(
                plan["control_and_fx"]["BTC"]["market_key"], btc["market_key"]
            )
            self.assertIsNone(selection(path, lambda: 200))

    def test_entry_exit_use_depth_dates_minimums_and_two_venue_costs(self):
        native = product("ALT", "USD", "gate")
        fx = product("USD")
        btc = product("BTC")
        plan = {"selection": [native], "control_and_fx": {"USD": fx, "BTC": btc}}
        q = event([native, fx, btc], 106, price=1)
        entry = adjudicate(plan, "entry", [q], 100)
        buy = entry["rank1"]
        self.assertTrue(buy["cross_venue"])
        self.assertEqual(len(buy["legs"]), 2)
        self.assertLessEqual(D(buy["cash_chf"]), 100)
        exit_q = event([native, fx, btc], 3712, price=1)
        sell = adjudicate(plan, "exit", [exit_q], 3706, entry)
        score = performance(plan, entry, sell)
        self.assertEqual(
            (score["entries"], score["exits"], score["unentered_cash_slots"]), (1, 1, 9)
        )
        self.assertLess(D(score["rank_final_chf"]), 1000)
        self.assertLess(D(score["btc_final_chf"]), 1000)
        for reason, field, value in [
            ("libro_caducado_o_previo", "ask_at", 99),
            ("profundidad", "ask_size", "1"),
        ]:
            other = deepcopy(q)
            other["sources"][native["market_key"]]["book"][field] = value
            row = adjudicate(plan, "entry", [other], 100)["rank1"]
            self.assertTrue(row["reason"].startswith(reason), row)
        bad = deepcopy(q)
        bad["sources"][fx["market_key"]]["rules"]["quantity_step"] = None
        self.assertIn(
            "reglas_incompletas",
            adjudicate(plan, "entry", [bad], 100)["rank1"]["reason"],
        )
        self.assertIsNone(
            performance(plan, entry, adjudicate(plan, "exit", [], 3706, entry))[
                "rank_final_chf"
            ]
        )

    def test_no_shared_depth_reuse_and_no_artificial_liquidity_on_retry(self):
        a, b, fx = (
            product("A", "USD", "gate"),
            product("B", "USD", "gate"),
            product("USD"),
        )
        plan = {"selection": [a, b], "control_and_fx": {"USD": fx}}
        q = event([a, b, fx], 106, price=1)
        q["sources"][fx["market_key"]]["book"]["ask_size"] = "110"
        later = deepcopy(q)
        later["observed_at"] = 108
        data = adjudicate(plan, "entry", [q, later], 100)
        self.assertEqual(data["rank1"]["status"], "valued")
        self.assertIn("profundidad", data["rank2"]["reason"])
        self.assertEqual(data["btc"]["reason"], "control_ausente")

    def test_partial_liquidation_reconciles_cash_residual_and_open_cost(self):
        plan = {"selection": [product("A"), product("B")]}
        entries = {
            "rank1": {"status": "valued", "cash_chf": "98.25",
                      "cash_residual_chf": "1.75", "cross_venue": False},
            "rank2": {"status": "valued", "cash_chf": "97",
                      "cash_residual_chf": "3", "cross_venue": True},
            "btc": {"status": "valued", "cash_residual_chf": "0.5"},
        }
        exits = {
            "rank1": {"status": "valued", "cash_chf": "89.25"},
            "rank2": {"status": "missing", "reason": "profundidad:kraken:USDTCHF"},
            "btc": {"status": "valued", "cash_chf": "1007.5"},
        }
        result = performance(plan, entries, exits)
        coverage = liquidation_coverage(result, entries, exits)
        self.assertIsNone(result["rank_final_chf"])
        # 800 uncommitted + 1.75 + 3 residual + 89.25 received = 894.
        self.assertEqual(D(coverage["known_cash_chf"]), 894)
        self.assertEqual(D(coverage["open_cost_chf"]), 97)
        self.assertEqual(D(coverage["break_even"]["cash"]["net_sale_proceeds_needed_chf"]), 106)
        self.assertEqual(D(coverage["break_even"]["btc"]["net_sale_proceeds_needed_chf"]), 114)
        self.assertEqual(D(coverage["break_even"]["btc"]["pct_of_open_cost"]), D(11400) / 97)
        self.assertEqual(coverage["unresolved"], {"rank2": "profundidad:kraken:USDTCHF"})
        exits["rank1"]["cash_chf"] = "250"
        exits["btc"] = {"status": "missing", "reason": "sin_captura_en_ventana"}
        coverage = liquidation_coverage(performance(plan, entries, exits), entries, exits)
        self.assertEqual(D(coverage["break_even"]["cash"]["net_sale_proceeds_needed_chf"]), 0)
        self.assertIsNone(coverage["break_even"]["btc"])
        self.assertEqual(coverage["btc_exit_status"], "sin_captura_en_ventana")

    def test_no_exit_capture_counts_holdings_only_and_cash_has_an_exact_value(self):
        plan = {"selection": [product("A"), product("B")], "control_and_fx": {}}
        incomplete = adjudicate(plan, "exit", [], 3600, {"rank1": {"status": "valued"}})
        self.assertEqual(incomplete["rank1"], {"status": "missing", "reason": "sin_captura_en_ventana"})
        self.assertEqual(incomplete["rank2"], {"status": "unentered"})
        self.assertEqual(incomplete["btc"], {"status": "unentered"})
        empty = adjudicate(plan, "exit", [], 3600)
        result = performance(plan, {}, empty)
        self.assertEqual(result["rank_final_chf"], "1000")
        cov = liquidation_coverage(result, {}, empty)
        self.assertEqual(cov["break_even"], {"cash": None, "btc": None})
        self.assertEqual(cov["btc_exit_status"], "unentered")

    def test_intent_committed_before_fetch_window_enforced_after_restart(self):
        btc = product("BTC")
        snap = {
            "schema": 1,
            "batches": 1,
            "venues": {"kraken": {btc["market_key"]: btc}},
        }
        with TemporaryDirectory() as t, closing(sqlite3.connect(":memory:")) as db:
            path = Path(t) / "snapshot.gz"
            path.write_bytes(gzip.compress(json.dumps(snap).encode()))
            db.row_factory = sqlite3.Row
            create(db)

            def grab(rows, phase):
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM cohorts").fetchone()[0], 1
                )
                return event(rows.values(), 106)

            advance(db, path, lambda: 100, lambda *a: self.fail("fetch before intent"))
            advance(db, path, lambda: 103, lambda *a: self.fail("early"))
            advance(db, path, lambda: 105, grab)
            advance(db, path, lambda: 107, lambda *a: self.fail("duplicate"))
            self.assertEqual(db.execute("SELECT due FROM cohorts").fetchone()[0], 3706)
            advance(db, path, lambda: 3705, lambda *a: self.fail("exit before due"))
            advance(
                db, path, lambda: 3800, lambda *a: self.fail("backfilled expired exit")
            )
            res = report(db)
            final = res["cohorts"][0]["result"]
            self.assertEqual(
                (final["entries"], final["exits"], final["missing_exits"]),
                (1, 0, ["rank1"]),
            )
            self.assertIsNone(final["rank_final_chf"])
            self.assertEqual(res["coverage"]["paired_with_btc_and_observed_entry"], 0)

    def test_restart_cannot_swap_out_a_selected_loser_or_fill_a_missed_hour(self):
        btc = product("BTC")
        replacement = product("OTHER", rank=100)
        with TemporaryDirectory() as t:
            snapshot = Path(t) / "snapshot.gz"
            journal = Path(t) / "study.db"

            def publish(r):
                snapshot.write_bytes(
                    gzip.compress(
                        json.dumps(
                            {
                                "schema": 1,
                                "batches": 1,
                                "venues": {"kraken": {r["market_key"]: r}},
                            }
                        ).encode()
                    )
                )

            publish(btc)
            with closing(sqlite3.connect(journal)) as db:
                db.row_factory = sqlite3.Row
                create(db)
                advance(db, snapshot, lambda: 100)
            publish(replacement)
            queries = []

            def capture(rows, phase):
                queries.extend(rows)
                return event(rows.values(), 106)

            with closing(sqlite3.connect(journal)) as db:
                db.row_factory = sqlite3.Row
                advance(db, snapshot, lambda: 105, capture)
                advance(db, snapshot, lambda: 108, capture)
                self.assertEqual(queries, [btc["market_key"]])
                advance(db, snapshot, lambda: 3705, lambda *a: self.fail("overlap"))
                advance(db, snapshot, lambda: 4500, lambda *a: self.fail("late exit"))
                advance(
                    db, snapshot, lambda: 4501, lambda *a: self.fail("backfilled hour")
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM cohorts").fetchone()[0], 1
                )
