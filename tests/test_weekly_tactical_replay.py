import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path

from market_replay import weekly_tactical_replay as study
from paper_trading import weekly_budget
from paper_trading.v2_market import SCALE


class TacticalReplay(unittest.TestCase):
    def test_defensive_and_cold_pilot_are_distinct_and_basket_is_shared(self):
        wallet = study.harness.Wallet()
        prices = dict.fromkeys(wallet.units, D("10"))
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(weekly_budget.SCHEMA)
            self.assertFalse(study.budget(db, "BTC", 0, 100000)["allow"])
            p = study.budget(db, "BTC", .5, 100000)
            self.assertEqual((p["budget_mode"], p["cap_pct"], p["crypto_cap_pct"]), ("pilot", .5, .5))
            self.assertEqual(study.room_cents(wallet, prices, "BTC", p), 5000)
            wallet.cash -= 5000
            wallet.units["ETH"] = 5 * SCALE
            self.assertEqual(study.room_cents(wallet, prices, "BTC", p), 0)

    def test_open_gap_or_simultaneous_allocations_cannot_break_commit_limit(self):
        w = study.harness.Wallet()
        opens = dict.fromkeys(w.units, D("10"))
        bars = {a: [1000, "10", "10", "10", "10", None, "100000", 200] for a in w.units}
        orders = {a: dict(qty=9 * SCALE, side="buy", from_close=1000, depth=D(999)) for a in ("BTC", "ETH")}
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(weekly_budget.SCHEMA)
            counts = study.Counter()
            study.settle(db, w, orders, bars, opens, 1000, 1, counts)
            self.assertEqual(len(w.fills), 1)
            self.assertEqual(counts["budget_rechecked_at_fill"], 1)
            self.assertEqual(weekly_budget.evidence(db, "core/BTC", 1001)[2], 0)

    def test_ledger_requires_closed_unmixed_new_cycle_and_recorded_veto(self):
        t = study.START_FORWARD
        p = dict(policy_version=weekly_budget.VERSION, source="weekly_crypto_regime", allow=True,
                 budget_mode="pilot", weekly_asset_pct=None, weekly_basket_pct=0)
        def ev(dt, asset, side, n, gross, policy=None, route="auto"):
            return (t + dt, asset, route, side, n, gross, 5, [20], policy)
        events = [ev(-10, "A", "fund", 1, 0), ev(1, "A", "buy", 5, 5000, p),
                  ev(2, "B", "buy", 4, 4000, p), ev(3, "B", "sell", 2, 1900),
                  ev(4, "C", "buy", 2, 2000, p), ev(5, "C", "sell", 2, 2400, route=None),
                  ev(6, "D", "buy", 1, 1000, p), ev(7, "D", "sell", 1, 950),
                  ev(8, "E", "buy", 1, 100, {**p, "weekly_basket_pct": 12})]
        before = study.realized(events, t + 6)
        self.assertIsNone(before["tactical_net_chf"])
        self.assertEqual(before["open_comparable"], 2)
        final = study.realized(events, t + 8)
        self.assertEqual((final["closed_paired"], final["open_comparable"], final["mixed_excluded"]), (1, 1, 1))
        self.assertEqual((final["tactical_net_chf"], final["tactical_reserved_net_chf"]), (-.60, -.60))
        self.assertEqual(final["strict_cashflow_chf"], 0)

    def test_order_receipts_are_read_only_and_conflicting_prior_caps_do_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "public-fixture.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE funding(asset,units,at);
                    CREATE TABLE scans(cycle INTEGER PRIMARY KEY,report);
                    CREATE TABLE fills(id,at,asset,side,units,gross,fee,cycle);
                    CREATE TABLE market_fills(request_id,wallet_asset,market_key,origin,side,units,gross,fee,at,receipt);
                """)
                policy = dict(policy_version=weekly_budget.VERSION, source="weekly_trend", allow=True,
                              budget_mode="pilot", weekly_asset_pct=0, weekly_basket_pct=12)
                for i, side, gross in ((1, "buy", 80000), (2, "sell", 80500)):
                    doc = dict(committee={"weekly_policy": policy}, cost_schedule={"per_side_bps": [40,20]})
                    db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (str(i), "@test", "example", "automatic", side, 1, gross, 100, study.START_FORWARD+i, json.dumps(doc)))
            before = path.read_bytes()
            result = study.observe(path, study.START_FORWARD + 3)
            self.assertEqual(result["closed_paired"], 1)
            self.assertEqual(result["tactical_net_chf"], 3)
            self.assertLess(result["tactical_reserved_net_chf"], 0)
            self.assertEqual(path.read_bytes(), before)
