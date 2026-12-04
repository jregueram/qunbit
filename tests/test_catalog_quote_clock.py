import unittest

from backend.markets import classify
from market_replay.catalog_quote_clock import inventory


class CatalogQuoteClockTests(unittest.TestCase):
    def test_same_cached_touch_can_receive_a_new_batch_clock(self):
        source = {"market_key":"kraken:XBTUSD", "venue":"kraken", "bid":10., "ask":11.,
                  "quote":"USD", "quote_volume_24h":60000}
        before = classify(source, None, 1000., 1001.)
        after = classify(source, before, 1030., 1031.)
        self.assertNotEqual(before["input_hash"], after["input_hash"])
        self.assertEqual((before["bid"],before["ask"]), (after["bid"],after["ask"]))
        data = {"schema":1,"venues":{"kraken":{"kraken:XBTUSD":after}},
                "sources":{"kraken":{"source_at":1030., "received_at":1031.}}}
        rows = inventory(data)["kraken"]
        self.assertEqual(rows["mejores_puntas_ordenadas"],1)
        self.assertEqual(rows["con_las_fechas_del_lote"],1)
        self.assertEqual(rows["con_campos_bid_at_y_ask_at"],0)

    def test_missing_clocks_are_not_counted_as_equal(self):
        row = dict(market_key="gate:X",venue="gate",bid=20.,ask=19.,
                   bid_at=1.,ask_at=None)
        data = {"schema":1,"venues":{"gate":{"gate:X":row}},"sources":{}}
        r = inventory(data)["gate"]
        self.assertEqual(r["pares"],1)
        self.assertEqual(r["mejores_puntas_ordenadas"],0)
        self.assertEqual(r["con_las_fechas_del_lote"],0)
        self.assertEqual(r["con_campos_bid_at_y_ask_at"],0)


if __name__ == "__main__":
    unittest.main()
