from io import BytesIO, StringIO
from types import SimpleNamespace
import unittest
from brokers.dukascopy.history import read_ticks
from brokers.ibkr.quotes import from_tick_by_tick
from brokers.mt5.quotes import from_tick
from brokers.oanda.practice import read_price


class Adapters(unittest.TestCase):
    def test_paper_only_readers(self):
        def fake(request, timeout):
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.host, "api-fxpractice.oanda.com")
            return BytesIO(
                b'{"prices":[{"tradeable":true,"instrument":"EUR_CHF","time":"2025-01-03T08:00:00Z","bids":[{"price":"0.93"}],"asks":[{"price":"0.94"}]}]}'
            )

        self.assertFalse(
            read_price("101-001-1234567-001", "demo", opener=fake)["execution_enabled"]
        )
        raw = "Gmt time,Ask,Bid\n03.01.2025 01:02:03.456,0.94,0.93\n"
        self.assertEqual(next(read_ticks(StringIO(raw), "EUR/CHF"))["bid"], "0.93")
        with self.assertRaises(ValueError):
            from_tick_by_tick(1, 1, 1, 2, session="live")
        self.assertEqual(
            from_tick_by_tick(1, 1, 1, 2, session="paper")["instrument"], "conId:1"
        )
        q = SimpleNamespace(time_msc=1000, bid=1, ask=2)
        with self.assertRaises(ValueError):
            from_tick("TEST", q, trade_mode=2)
        self.assertFalse(from_tick("TEST", q, trade_mode=0)["execution_enabled"])
