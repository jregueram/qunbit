import unittest
from copy import deepcopy
from fractions import Fraction as F

from market_replay import episode_btc_trades as t
from paper_trading.v2_market import SCALE


def trade(i, at, price):
    return [str(price), "1", at, "b", "m", "", i]


class ArchivedTrades(unittest.TestCase):
    def test_strictly_prior_ties_and_age_boundary(self):
        q = t.PriorTrades([[1, "100", "2"], [2, "100", "3"], [3, "160", "1000"]])
        self.assertIsNone(q.at(100, 300))
        self.assertEqual(q.at(160, 60), 3)
        self.assertEqual(q.at(F("160.1"), 60), 1000)
        self.assertIsNone(q.at(F("220.00001"), 60))

    def test_pagination_overlap_matches_and_crosses_cut(self):
        start, end = t.START, t.END
        rows = [
            trade(9, start + 1, 2),
            trade(10, start + 4, 3),
            trade(11, end, 4),
            trade(12, end + 1, 5),
        ]
        pages = iter(
            [
                (rows[:2], start * 10**9 + 4 * 10**9, "a"),
                (rows[1:], (end + 1) * 10**9, "b"),
            ]
        )
        result = t.download(fetch=lambda _: next(pages), delay=0)
        self.assertEqual([r[0] for r in result["trades"]], [9, 10])
        self.assertEqual(result["first_after_cut"][0], 11)
        t.validate(result)
        damaged = deepcopy(result)
        damaged["pages"][1]["since"] = str(t.START)
        with self.assertRaisesRegex(ValueError, "paginación"):
            t.validate(damaged)
        for bad in ([trade(10, start + 4, 5), *rows[2:]], [trade(13, end, 4)]):
            pages = iter(
                [(rows[:2], (start + 4) * 10**9, "a"), (bad, (end + 1) * 10**9, "b")]
            )
            with self.assertRaisesRegex(ValueError, "Hueco"):
                t.download(fetch=lambda _, stream=pages: next(stream), delay=0)

    def test_paired_moves_partial_sells_and_missing_coverage(self):
        q = t.PriorTrades([[1, "9", "10"], [2, "109", "11"], [3, "299", "5.5"]])
        case = {
            "events": [
                ["a", 10, "buy", 2 * SCALE, "20"],
                ["b", 110, "sell", SCALE, "21"],
                ["c", 300, "sell", SCALE, "20"],
            ],
            "move": "1",
            "net_cents": 41,
        }
        # 40 CHF in BTC earns 4 CHF; an exposure of 21 CHF then loses half, or 10.50 CHF.
        full = t.stats([case], q, 60)
        self.assertEqual(
            full["primario_episodios_completos"],
            {
                "intervalos": 2,
                "activo_chf": 1.0,
                "btc_chf": -6.5,
                "efectivo_chf": 0,
                "activo_menos_btc_chf": 7.5,
                "exposicion_chf_segundos": 7990.0,
            },
        )
        open_gap = t.stats([case], t.PriorTrades(q.trades[:2]), 60)
        self.assertEqual(open_gap["subtotal_intervalos_cubiertos"]["btc_chf"], 4.0)
        self.assertEqual(open_gap["neto_paper_excluido_centimos"], 41)
        self.assertIsNone(open_gap["primario_episodios_completos"])
        self.assertEqual(
            t.stats([case], t.PriorTrades(q.trades[:2]), 300)["episodios_completos"], 1
        )


if __name__ == "__main__":
    unittest.main()
