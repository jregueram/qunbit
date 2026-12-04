import unittest
from fractions import Fraction as F

from market_replay import episode_btc_reference as btc
from paper_trading.v2_market import SCALE
from paper_trading.v2_stream import PUBLIC_SOURCES


def row(key, time, mid, **updates):
    book = {
        "bid": str(mid),
        "ask": str(mid),
        "bid_at": time,
        "ask_at": time,
        "received_at": time,
    }
    book.update(updates)
    return [key, time, book, True, PUBLIC_SOURCES[0]]


def case_data(books):
    return {
        "snapshot_sha256": btc.SNAPSHOT,
        "selection_sha256": btc.SELECTION,
        "books": books,
        "cases": [
            {
                "events": [
                    ["a", 100, "buy", 2 * SCALE, "100"],
                    ["b", 200, "sell", SCALE, "110"],
                    ["c", 300, "sell", SCALE, "95"],
                ],
                "move": "5",
                "net_cents": -15,
            }
        ],
    }


class BtcReference(unittest.TestCase):
    def test_exact_gross_moves_same_capital_with_partial_sale(self):
        self.assertEqual(btc.matched_interval(2 * SCALE, 100, 110, 10, 12), (20, 40))
        self.assertEqual(btc.matched_interval(SCALE, 110, 95, 12, 11), (-15, F(-55, 6)))
        r = btc.analyze(
            case_data([row("k", 96, 10), row("s", 199, 12), row("z", 300, 11)])
        )
        self.assertEqual(
            (
                r["intervalos"],
                r["episodios_completos"],
                r["completos_por_debajo_de_btc"],
            ),
            (2, 1, 1),
        )
        self.assertEqual(
            r["resultado_primario"],
            {
                "activo_chf": 5.0,
                "btc_chf": 30.833333,
                "activo_menos_btc_chf": -25.833333,
                "efectivo_chf": 0,
            },
        )
        self.assertEqual(r["completos_con_caida"], 0)

    def test_missing_first_endpoint_keeps_coverage_and_partial_separate(self):
        r = btc.analyze(
            case_data(
                [row("future", 100.001, 10), row("b", 198, 12), row("z", 300, 11)]
            )
        )
        self.assertEqual(r["intervalos_admitidos"], 1)
        self.assertEqual(r["subtotal_intervalos_cubiertos"]["btc_chf"], -9.166667)
        self.assertIsNone(r["resultado_primario"])
        self.assertEqual(r["neto_paper_excluido_centimos"], -15)
        empty = btc.analyze(case_data([row("b", 200, 12)]))
        self.assertIsNone(empty["subtotal_intervalos_cubiertos"])

    def test_rejects_late_source_future_touch_and_distinct_spreads_in_tie(self):
        original = row("r", 90, 8)
        same = row("q", 90, 8)
        later = row("after", 90, 100, received_at=100.001)
        wrong = row("fake", 95, 1)
        wrong[-1] = "local"
        self.assertEqual(btc.btc_at(100, [original, same, later, wrong])["mid"], "8")
        clash = row("different", 90, 8, bid="7", ask="9")
        self.assertEqual(
            btc.btc_at(100, [original, clash])["state"], "conflicto_en_ultimo_registro"
        )
        for bad in (
            row("future_touch", 90, 8, bid_at=92),
            row("old", 99, 8, ask_at=39.9),
            row("invalid", 99, 8, received_at="abc"),
        ):
            self.assertNotEqual(btc.btc_at(100, [bad])["state"], "admitido")
        missing_rx = row("legacy", 90, 8)
        del missing_rx[2]["received_at"]
        self.assertEqual(btc.btc_at(100, [missing_rx])["mid"], "8")
        missing_rx[-2:] = [False, "kraken · XBTCHF"]
        self.assertNotEqual(btc.btc_at(100, [missing_rx])["state"], "admitido")
        self.assertEqual(btc.btc_at(100, [row("edge", 40, 8)])["mid"], "8")

    def test_snapshot_identity_price_and_cash_must_match(self):
        for vals in ((1, 1, 1, 0, 1), (-1, 1, 1, 1, 1)):
            with self.assertRaises(ValueError):
                btc.matched_interval(*vals)
        raw = case_data([])
        raw["cases"][0]["move"] = "5.01"
        with self.assertRaisesRegex(ValueError, "movimiento"):
            btc.analyze(raw)
        with self.assertRaisesRegex(ValueError, "selección"):
            btc.analyze(raw | {"selection_sha256": "otra"})


if __name__ == "__main__":
    unittest.main()
