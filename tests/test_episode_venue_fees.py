import unittest
from datetime import datetime

from market_replay.episode_venue_fees import (
    analyze,
    apportioned,
    charged_count,
    row_evidence,
)

AT = datetime.fromisoformat("2026-12-03T11:00:00+00:00").timestamp()
ROUTE = ("mexc:COINUSDT", "kraken:USDTCHF")


def fill(
    side,
    gross,
    *,
    charged=None,
    day="2026-12-03",
    bps=8,
    fx_basis="kraken_stable_base_or_fx_tier1",
):
    receipt = {
        "side": side,
        "market_key": ROUTE[0],
        "asset": "COIN",
        "quote_currency": "USDT",
        "fx_book": {"bid": "0.88"},
        "cost_schedule": {
            "schedule_checked": day,
            "per_side_bps": [bps, 20],
            "basis": ["mexc_public_symbol_taker", fx_basis],
        },
    }
    return row_evidence(
        receipt, charged if charged is not None else 20, ROUTE, AT, gross
    )


class VenueFeeAttribution(unittest.TestCase):
    def test_rounding_minimum_compounding_and_legacy_charge(self):
        self.assertEqual(apportioned(10000, [8, 20]), [10, 21])
        self.assertEqual(apportioned(10000, [80, 20]), [80, 21])
        self.assertEqual(apportioned(100, [80, 20]), [5, 5])
        self.assertEqual(apportioned(10000, [20]), [20])
        self.assertEqual(charged_count(10000, 10, None, 2), 1)
        self.assertEqual(charged_count(10000, 20, 2, 2), 2)
        self.assertIsNone(charged_count(10000, 10, 2, 2))
        self.assertIsNone(charged_count(10000, 19, None, 2))

    def test_source_for_each_leg_and_frozen_source_date(self):
        buy = fill("buy", 10000)
        self.assertEqual(
            [x[1] for x in buy["provenance"]],
            ["tasa_publica_del_par", "tabla_publica_de_nivel"],
        )
        self.assertEqual(buy["alternative"], [10, 21])
        for day in ("2026-12-04", "no-date"):
            self.assertNotIn("alternative", fill("buy", 10000, day=day))
        self.assertEqual(
            fill("buy", 10000, fx_basis="kraken_unknown")["provenance"][1][1],
            "otra_reserva_archivada",
        )

    def test_zero_profit_before_fees_and_median_with_two_branches(self):
        rows = [fill("buy", 10000), fill("sell", 10000, charged=10)]
        result = analyze([(rows, -30)], per_pair=True)
        t = result["total"]
        self.assertEqual(
            (
                t["neto_paper_centimos"],
                t["reserva_principal_centimos"],
                t["reserva_conversion_centimos"],
                t["neto_reserva_episodios_completos_centimos"],
            ),
            (-30, 20, 42, -62),
        )
        self.assertEqual(
            (t["paper_sin_desglose_centimos"], t["paper_conversion_centimos"]), (10, 10)
        )
        self.assertEqual(
            result["distribucion_neto_centimos"]["total"]["antes_comisiones"][
                "empates"
            ],
            1,
        )
        self.assertEqual(
            result["comision_por_fill_centimos"]["total"]["paper"]["mediana"], 15
        )
        self.assertEqual(len(result["procedencia_por_producto"]), 2)
        with self.assertRaises(ValueError):
            analyze([(rows, -31)])

    def test_missing_schedule_excludes_whole_episode_from_counterfactual(self):
        before = fill("buy", 10000)
        late = fill("sell", 10000, day="2026-12-05")
        res = analyze([([before, late], -40)])
        self.assertEqual(res["distribucion_neto_centimos"]["mexc"]["reserva"], {"n": 0})
        self.assertEqual(res["total"]["fills_reserva_completa"], 1)
        self.assertEqual(res["total"]["neto_paper_centimos"], -40)

    def test_missing_rate_table_is_labeled_reconstructed_even_for_known_product(self):
        r = {
            "side": "sell",
            "market_key": ROUTE[0],
            "asset": "COIN",
            "quote_currency": "USDT",
            "fx_book": {"bid": "0.88"},
        }
        row = row_evidence(r, 10, ROUTE, AT, 10000)
        self.assertEqual(row["alternative"], [40, 21])
        self.assertEqual(
            [p[1] for p in row["provenance"]], ["reconstruida", "reconstruida"]
        )
