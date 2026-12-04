import gzip
import json
import unittest

from market_replay import strategy_comparison as audit
from paper_trading.v2_market import PAIRS, SCALE, Book, D


class CausalComparison(unittest.TestCase):
    def test_fill_requires_later_executable_side_and_caps_actual_quantity(self):
        wallet = audit.Portfolio()
        wallet.pending["BTC"] = audit.Intent("BTC", "buy", 100, SCALE * 2, 0.12)

        def book(at, displayed):
            return Book(D("99.9"), D("100.1"), D(8), D(displayed), at, at)

        unchanged = dict.fromkeys(PAIRS, book(100, 4))
        future = dict.fromkeys(PAIRS, book(103, 4))
        wallet.settle(101, unchanged, unchanged)
        wallet.settle(102, future, future)
        self.assertFalse(wallet.fills)
        next_books = dict.fromkeys(PAIRS, book(103, "0.5"))
        wallet.settle(104, next_books, next_books)
        self.assertEqual(len(wallet.fills), 1)
        asset, side, qty, decision, book_at, executed, gross, fee = wallet.fills[0]
        self.assertEqual((asset, side, qty), ("BTC", "buy", SCALE // 2))
        self.assertLess(decision, book_at)
        self.assertLessEqual(book_at, executed)
        self.assertEqual(wallet.cash, audit.INITIAL - gross - fee)
        self.assertEqual(wallet.held["BTC"], qty)
        self.assertGreater(wallet.spread, 0)
        self.assertGreater(wallet.slip, 0)
        self.assertGreater(fee, 0)
        self.assertLess(wallet.equity(next_books), audit.INITIAL)

    def test_public_prefix_removing_future_candles_and_quotes_is_identical(self):
        capture = json.loads(gzip.decompress(audit.INPUT.read_bytes()))
        # Cross a five-minute close with enough observations on each side.
        frames = capture["frames"][:90]
        cutoff = frames[40]["t"]
        rows = {
            a: [r for r in bars if r[0] + 300 <= cutoff]
            for a, bars in capture["ohlc"].items()
        }
        full, _, trace = audit.replay(frames, capture["ohlc"])
        part, _, prefix = audit.replay(frames[:41], rows)
        self.assertEqual(trace[:41], prefix)
        self.assertGreater(full["qunbit_screen"].scored, 0)
        for name in audit.NAMES:
            self.assertEqual(
                [f for f in full[name].fills if f[5] <= cutoff], part[name].fills
            )
        self.assertEqual(full["cash"].cash, audit.INITIAL)
        self.assertEqual(full["cash"].fills, [])


if __name__ == "__main__":
    unittest.main()
