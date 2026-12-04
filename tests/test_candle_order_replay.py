import unittest
from unittest.mock import patch

from market_replay import cost_guard_study as replay
from paper_trading.v2_market import SCALE


class CandleOrderReplay(unittest.TestCase):
    def setUp(self):
        self.times = [300 * i for i in range(35)]
        # At index 32 the five-bar change is negative (100/110),
        # but duplicating the current close makes it positive (100/90).
        prices = [95] * 35
        prices[27:29] = [110, 90]
        prices[32:] = [100, 103, 105]
        self.bars = [[t, str(p), str(p), str(p), str(p), None, "20000", 5]
                     for t, p in zip(self.times, prices)]
        self.cost = replay.SCENARIOS["paper_10bp"]

    def run_replay(self, scan, end=35, bars=None):
        with patch.object(replay, "scan", scan):
            return replay.simulate(self.times[:end], {"BTC": (bars or self.bars)[:end]},
                                   32, end, "guard", self.cost)

    def test_vote_uses_five_distinct_intervals_and_settles_the_selected_side(self):
        snapshots = []
        def scanner(asset, history, book, *, signal, **kwargs):
            snapshots.append((history[:], float(book.mid), signal))
            side = {1: "buy", 2: "sell"}.get(len(snapshots))
            choice = {"side": side, "quantity": "1"} if side else None
            return {"candidates": 1, "unique_feasible": int(bool(side)), "selected": choice}

        report, tape = self.run_replay(scanner)
        history, current, vote = snapshots[0]
        self.assertEqual((len(history), history[-5], history[-1], current, vote),
                         (31, 110.0, 95.0, 100.0, "sell"))
        self.assertEqual((report["buys"], report["sells"]), (1, 1))
        self.assertEqual([(r[0], r[2], r[3], r[6]) for r in tape["fills"]],
                         [(self.times[33], "buy", SCALE, self.times[33]),
                          (self.times[34], "sell", SCALE, self.times[34])])
        self.assertEqual([(r[0], r[2]) for r in tape["decisions"][:2]],
                         [(self.times[33], "buy"), (self.times[34], "sell")])
        self.assertGreater(tape["fills"][0][4], 10300)
        self.assertLess(tape["fills"][1][4], 10500)

    def test_changed_future_and_untraded_next_candle_do_not_rewrite_the_decision(self):
        def scanner(asset, history, book, **kwargs):
            return {"candidates": 1, "unique_feasible": 1,
                    "selected": {"side": "buy", "quantity": "1"}}
        _, prefix = self.run_replay(scanner, end=33)
        altered = [row.copy() for row in self.bars]
        altered[33][6:] = ["0", 0]
        result, full = self.run_replay(scanner, bars=altered)
        self.assertEqual(prefix["decisions"], full["decisions"][:1])
        self.assertEqual(result["execution_rejections"]["no_open_trade"], 1)
        self.assertEqual(full["fills"], [])

    def test_invalid_selected_side_fails_before_bookkeeping(self):
        def scanner(*args, **kwargs):
            return {"candidates": 1, "unique_feasible": 1,
                    "selected": {"side": "hold", "quantity": "1"}}
        with self.assertRaisesRegex(ValueError, "invalid side"):
            self.run_replay(scanner)

    def test_scanner_gets_thirty_two_past_bars_when_requested(self):
        observations = []
        def observer(asset, history, book, **kwargs):
            observations.append((history, float(book.mid)))
            return {"candidates": 0, "unique_feasible": 0, "selected": None}
        with patch.object(replay, "scan", observer):
            replay.simulate(self.times, {"BTC": self.bars}, 32, 33, "guard", self.cost,
                            previous_closes=32)
            with self.assertRaisesRegex(ValueError, "warmup"):
                replay.simulate(self.times, {"BTC": self.bars}, 31, 33, "guard", self.cost,
                                previous_closes=32)
        self.assertEqual(observations, [([float(row[4]) for row in self.bars[:32]], 100.0)])
