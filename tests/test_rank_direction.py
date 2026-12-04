import json
import sqlite3
import unittest
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from market_replay import rank_direction as direction
from market_replay import rank_forward as rank
from tests.test_rank_forward import event, product


class RankDirection(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        rank.create(self.db)
        self.slot = direction.START

    def record(self, leaders, fx=None, shared_limit=None, exit_products=None):
        intent = self.slot + 4
        btc = product("BTC")
        controls = {"BTC": btc}
        if fx:
            controls[fx["base"]] = fx
        plan = {
            "protocol": rank.PROTOCOL,
            "protocol_sha256": direction.PLAN_HASH_LF,
            "snapshot_sha256": "fixture",
            "observed_at": intent,
            "selection": leaders,
            "control_and_fx": controls,
        }
        rows = [*leaders, *controls.values()]
        entry = event(rows, intent + 6, price=1 if fx else 10)
        if shared_limit:
            entry["sources"][fx["market_key"]]["book"]["ask_size"] = str(shared_limit)
        due = intent + 6 + rank.HORIZON
        sell = event(rows if exit_products is None else exit_products, due + 6, price=1 if fx else 9)
        if not fx:
            for capture in (entry, sell):
                for src in capture["sources"].values():
                    src["rules"]["quantity_step"] = "1"
        entries = rank.adjudicate(plan, "entry", [entry], intent)
        exits = rank.adjudicate(plan, "exit", [sell], due, entries)
        self.db.execute(
            "INSERT INTO cohorts VALUES(?,?,?,?,?,?,?,?)",
            (self.slot, intent, json.dumps(plan), b"", json.dumps(entries), due, json.dumps(exits), "{}"),
        )
        self.db.executemany("INSERT INTO captures VALUES(?,?,1,?)", [
            (self.slot, "entry", json.dumps(entry)), (self.slot, "exit", json.dumps(sell)),
        ])

    def hour_result(self):
        row = self.db.execute("SELECT * FROM cohorts").fetchone()
        return direction.evaluate_hour(self.db, row)

    def test_idle_slot_keeps_cash_and_differential_matches_touch_fees_and_slippage(self):
        self.record([dict(product("A"), research_signal="sell")])
        h = self.hour_result()
        self.assertEqual(h["status"], "paired")
        self.assertEqual(h["buy_only"]["final_chf"], "1000")
        entry = D(9) * 10 * D("1.0005") * D("1.002")
        exit_proceeds = D(9) * 9 * D("0.9995") * D("0.998")
        self.assertEqual(D(h["difference_chf"]), entry - exit_proceeds)
        self.assertEqual(D(h["control"]["spent_chf"]), entry)
        self.assertEqual(h["buy_only"]["btc_final_chf"], h["control"]["btc_final_chf"])

    def test_independent_books_per_arm_and_unobserved_exit_preserves_original_rank(self):
        a = dict(product("A", "USD", "gate"), research_signal="watch")
        b, fx = product("B", "USD", "gate"), product("USD")
        self.record([a, b], fx, shared_limit=110, exit_products=[a, fx, product("BTC")])
        h = self.hour_result()
        self.assertEqual(h["status"], "unvalued_open_position")
        self.assertEqual(h["control"]["round_trips"], 1)
        self.assertEqual(h["buy_only"]["entries"], 1)
        self.assertEqual(h["buy_only"]["missing_exit_slots"], ["rank2"])
        self.assertIsNone(h["difference_chf"])

    def test_divergence_or_different_plan_quarantines_the_hour(self):
        self.record([product("A")])
        self.db.execute("UPDATE cohorts SET entry='{}'")
        self.assertEqual(self.hour_result()["status"], "control_receipt_mismatch")
        self.db.execute("UPDATE cohorts SET plan=json_set(plan,'$.protocol_sha256','different')")
        self.assertEqual(self.hour_result()["status"], "incompatible_plan")

    def test_fixed_registration_and_single_final_read(self):
        self.record([product("A")])
        self.db.execute("INSERT INTO cohorts VALUES(?,?,?,?,?,?,?,?)",
                        (self.slot - 3600, self.slot - 3500, "invalid", b"", None, None, None, None))
        def prevent_outcome_read(operation, table, column, database, trigger):
            protected = table == "captures" or table == "cohorts" and column in ("entry", "exit", "plan")
            return sqlite3.SQLITE_DENY if operation == sqlite3.SQLITE_READ and protected else sqlite3.SQLITE_OK

        self.db.set_authorizer(prevent_outcome_read)
        with (
            patch.object(direction, "evaluate_hour", side_effect=AssertionError("early look")),
            patch.object(direction.time, "time", return_value=direction.REVIEW - 1),
        ):
            initial = direction.report(self.db, self.slot - 1)
            self.assertEqual(initial["coverage"], {"upcoming": 168})
            sealed = direction.report(self.db, direction.REVIEW + 3600)
            self.assertIsNone(sealed["economics"])
            self.assertEqual(sealed["coverage"], {"absent": 167, "sealed": 1})
        self.db.set_authorizer(None)
        with patch.object(direction.time, "time", return_value=direction.REVIEW):
            final = direction.report(self.db, direction.REVIEW)
        self.assertEqual(final["coverage"], {"absent": 167, "paired": 1})
        self.assertEqual(final["economics"]["decision"], "indeterminate_coverage")
        self.assertEqual([D(final["economics"]["mean_difference_chf"]), len(final["hours"])], [0, 168])
        with patch.object(direction, "VALUATION_HASH", "unexpected"):
            with self.assertRaises(ValueError):
                direction.report(self.db, direction.REVIEW)

    def test_registered_protocol_hashes_accept_line_endings_and_reject_edits(self):
        rank_text = rank.RULES.read_text(encoding="utf-8")
        for content, expected in ((rank_text, direction.PLAN_HASH_LF),
                                  (rank_text.replace("\n", "\r\n"), direction.PLAN_HASH_CRLF)):
            self.assertEqual(rank.fingerprint(content.encode("utf-8")), expected)
        self.record([product("A")])
        self.db.execute("UPDATE cohorts SET plan=json_set(plan,'$.protocol_sha256',?)",
                        (direction.PLAN_HASH_CRLF,))
        self.assertEqual(self.hour_result()["status"], "paired")
        original = direction.RULES.read_text(encoding="utf-8")
        with TemporaryDirectory() as tmp:
            rules = Path(tmp) / "protocol.md"
            with patch.object(direction, "RULES", rules):
                rules.write_bytes(original.replace("\n", "\r\n").encode("utf-8"))
                self.assertEqual(direction.report(self.db)["protocol_sha256"], direction.PROTOCOL_HASH)
                rules.write_bytes((original + "otra regla").encode("utf-8"))
                with self.assertRaisesRegex(ValueError, "protocolo"):
                    direction.report(self.db)

    def test_acceptance_requires_absolute_gain_and_survives_omitting_each_day(self):
        self.record([product("A")])
        h = self.hour_result()
        h["control"]["final_chf"] = "999"
        h["buy_only"]["final_chf"] = "1001"
        h["difference_chf"] = "2"
        hours = [deepcopy(h) | {"slot": self.slot + i * direction.HOUR} for i in range(168)]
        valid = direction.economics(hours)
        self.assertEqual(valid["decision"], "independent_replication_warranted")
        self.assertEqual(valid["leave_one_day_out_mean_chf"], ["2", "2"])
        for r in hours:
            r["buy_only"]["final_chf"] = "1000"
            r["difference_chf"] = "1"
        self.assertEqual(direction.economics(hours)["decision"], "reject_in_this_window")
        for i, r in enumerate(hours):
            r["buy_only"]["final_chf"] = "1012" if i < 24 else "999"
            r["difference_chf"] = "13" if i < 24 else "0"
        self.assertEqual(direction.economics(hours)["decision"], "insufficient_evidence")

    def test_running_observer_publishes_sealed_coverage_then_final_even_without_new_market_rows(self):
        self.record([product("A")])
        latest = (self.slot, self.slot + 4, 1, self.slot + 3610, 1)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "rank-direction-latest.json"
            with patch.object(direction.time, "time", return_value=self.slot + 7200):
                marker = rank.publish_direction(self.db, path, None, latest, self.slot + 7200)
                self.assertIsNone(json.loads(path.read_text())["economics"])
                with patch.object(direction, "report", side_effect=AssertionError("duplicate")):
                    self.assertEqual(
                        rank.publish_direction(self.db, path, marker, latest, self.slot + 7201),
                        marker,
                    )
            with patch.object(direction.time, "time", return_value=direction.REVIEW):
                rank.publish_direction(self.db, path, marker, latest, direction.REVIEW)
            final = json.loads(path.read_text())
            self.assertEqual(final["coverage"]["paired"], 1)
            self.assertEqual(final["economics"]["decision"], "indeterminate_coverage")
            self.assertFalse(path.with_suffix(".tmp").exists())


if __name__ == "__main__":
    unittest.main()
