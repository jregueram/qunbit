from pathlib import Path
import sqlite3
import tempfile
import unittest
from agents.opportunity_routing import POLICY
from paper_trading.qwen_execution import current, grant_coverage, journal_matches


class GrantCoverageTests(unittest.TestCase):
    def verdict(self, side, gross, fee=10, **kwargs):
        proposal = dict(market="gate:JELLYJELLY_USDT", side=side, action="pass", quantity="432.32",
                        pretrade_consensus=dict(policy=POLICY, status="timely", hp_opinion="PASS", finished=10, expires=60),
                        evidence=dict(route="extended", gross_chf="12.87", fee_chf="0.10"))
        arguments = (proposal, proposal["market"], side, kwargs.get("quantity","432.32"), gross, fee, kwargs.get("now",12))
        state, reason = grant_coverage(*arguments)
        self.assertEqual(current(*arguments), state=="valid")
        return state, reason

    def test_buy_reprices_up_one_cent_without_increasing_its_budget(self):
        self.assertEqual(self.verdict("buy",1287),("valid",None))
        self.assertEqual(self.verdict("buy",1286),("valid",None))
        state, message = self.verdict("buy",1288)
        self.assertEqual(state, "quote_changed")
        self.assertIn("12.98",message)
        self.assertIn("12.97",message)

    def test_sell_reprices_only_when_net_proceeds_decline(self):
        self.assertEqual(self.verdict("sell",1288),("valid",None))
        state, message = self.verdict("sell",1286)
        self.assertEqual(state, "quote_changed")
        self.assertIn("12.76",message)
        self.assertIn("12.77",message)

    def test_fee_quantity_and_deadline_have_distinct_outcomes(self):
        self.assertEqual(self.verdict("buy",1285,11)[0],"quote_changed")
        self.assertEqual(self.verdict("buy",1287,quantity="432.33")[0],"invalid")
        self.assertEqual(self.verdict("buy",1287,now=60)[0],"expired")

    def test_journal_failure_is_observable_and_cannot_authorize_a_fill(self):
        decision={"action":"pass","authority":"native_paper_routing",
                  "pretrade_consensus":{"policy":POLICY,"request_id":"abc","seq":1}}
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(journal_matches(Path(d),"abc",decision))
            with self.assertRaises(sqlite3.OperationalError):
                journal_matches(Path(d),"abc",decision,report_read_errors=True)
