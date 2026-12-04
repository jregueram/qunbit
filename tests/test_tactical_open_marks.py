import unittest
from decimal import Decimal as D

from market_replay import tactical_open_marks as m


class TacticalOpenMarks(unittest.TestCase):
    now = m.cohort.START_FORWARD + 200

    def book(self, bid, size=1000, at=None):
        when = self.now - 2 if at is None else at
        return dict(bid=str(bid), ask=str(bid + 1), bid_size=str(size), ask_size=str(size),
                    bid_at=when, ask_at=when, received_at=when)

    def lot(self, base, quote):
        return dict(base=base, quote=quote, quantity_step="0.01", min_quote="0.1",
                    min_quantity="0.01", catalog_observed_at=self.now - 100)

    def episode(self, name, rates=(40,), units=6):
        return dict(last_fill=self.now - 20, route=name, paid=10000, proceeds=4400, fees=15,
                    reserve=58, known_rates=True, units=units * m.SCALE, entry_rates=list(rates))

    @staticmethod
    def capacity(key, data, at):
        legs = {key: D(data["native_book"]["bid_size"])}
        if data["fx_book"]:
            legs["kraken:USDTCHF"] = D(data["fx_book"]["bid_size"])
        return legs

    def test_partial_sale_then_exit_reconciles_by_hand(self):
        # 100.00 CHF paid; 4 units already sold for 44.00 gross. Mark 6 more at bid 9.
        native = "kraken:EXAMPLECHF"
        mark = dict(source="kraken · EXAMPLECHF", native_book=self.book(9), fx_book=None)
        out = m.value({"X": self.episode(native)}, {"X": mark},
                      {native: self.lot("EXAMPLE", "CHF")}, self.now, self.capacity)
        p = out["private_marks"]["X"]
        self.assertEqual(p["remaining_gross_cents"], 5397)
        self.assertEqual(p["remaining_paper_fee_cents"], 6)
        self.assertEqual(p["remaining_reserved_fee_cents"], 22)
        self.assertEqual(out["summary"]["incremental_paper_pnl_chf"], -2.24)
        self.assertEqual(out["summary"]["incremental_reserved_pnl_chf"], -2.83)

    def test_shared_fx_cannot_be_sold_twice_and_unpriced_assets_are_not_zero(self):
        episodes, marks, rules = {}, {}, {"kraken:USDTCHF": self.lot("USDT", "CHF")}
        for letter in ("A", "B"):
            key = "gate:" + letter + "_USDT"
            episodes[letter] = self.episode(key, (20, 20), 4)
            rules[key] = self.lot(letter, "USDT")
            marks[letter] = dict(source="gate · " + letter + "_USDT × Kraken USDTCHF",
                                 native_book=self.book(10), fx_book=self.book(1, 60))
        out = m.value(episodes, marks, rules, self.now, self.capacity)
        self.assertEqual(out["summary"]["individually_priced"], 2)
        self.assertEqual(out["summary"]["shared_shortfalls"], 1)
        self.assertIsNone(out["summary"]["incremental_paper_pnl_chf"])
        self.assertEqual(out["private_marks"]["A"]["depth_by_leg"]["kraken:USDTCHF"]["required"], "39.98")
        # A book stamped at the same instant as the last fill cannot price a later liquidation.
        marks["B"]["fx_book"] = self.book(1, 1000, episodes["B"]["last_fill"])
        out = m.value(episodes, marks, rules, self.now, self.capacity)
        self.assertEqual(out["summary"]["individually_priced"], 1)
        self.assertIsNone(out["summary"]["incremental_reserved_pnl_chf"])

    def test_future_catalog_missing_fees_and_consumed_depth(self):
        key = "mexc:THINGCHF"
        row = self.episode(key)
        row["entry_rates"] = None
        marks = {"X": dict(source="mexc · THINGCHF", native_book=self.book(9), fx_book=None)}
        lot = self.lot("THING", "CHF")
        args = {"X": row}, marks, {key: lot}, self.now
        status = m.value(*args, self.capacity)["summary"]
        self.assertEqual(status["incremental_paper_pnl_chf"], -2.24)
        self.assertIsNone(status["incremental_reserved_pnl_chf"])
        out = m.value(*args, lambda key, data, now: {key: D(4)})
        self.assertEqual(out["summary"]["status"], "sin_valoracion")
        lot["catalog_observed_at"] = self.now + 1
        out = m.value(*args, self.capacity)
        self.assertIsNone(out["summary"]["incremental_paper_pnl_chf"])

    def test_inherited_manual_and_already_closed_are_excluded(self):
        t = m.cohort.START_FORWARD
        tagged = dict(policy_version=m.cohort.weekly_budget.VERSION, allow=True, budget_mode="pilot",
                      source="weekly_physical", weekly_asset_pct=0)
        def ev(dt, asset, route, side, qty, policy=None):
            return t + dt, asset, route, side, qty, 1000, 5, [20], policy
        events = [ev(-20, "old", None, "fund", 2), ev(3, "old", "r", "buy", 1, tagged),
                  ev(4, "manual", "s", "buy", 4, tagged), ev(5, "manual", None, "sell", 1),
                  ev(8, "closed", "x", "buy", 1, tagged), ev(10, "closed", "x", "sell", 1),
                  ev(12, "open", "z", "buy", 3, tagged), ev(14, "open", "z", "sell", 1),
                  ev(30, "open", "z", "sell", 2)]
        closed, opened = m.cohort.attribution(events, t + 20)
        self.assertEqual((closed["closed_paired"], closed["mixed_excluded"]), (1, 1))
        self.assertEqual(list(opened), ["open"])
        self.assertEqual((opened["open"]["last_fill"], opened["open"]["units"]), (t + 14, 2))
