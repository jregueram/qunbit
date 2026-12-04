import unittest
from copy import deepcopy
from decimal import Decimal as D
from fractions import Fraction as F

from market_replay.episode_fx_attribution import (
    breakdown,
    model_costs,
    observations,
    split_product,
)
from paper_trading.v2_market import SCALE, stamp


def book(bid, ask, at):
    return {
        "bid": str(bid),
        "ask": str(ask),
        "bid_at": at,
        "ask_at": at,
        "received_at": at,
    }


def fixture(side, at, n_prices, f_prices, gross, price, units=1):
    native = book(*n_prices, at)
    fx = book(*f_prices, at) if f_prices else None
    symbol = "XUSD" if fx else "XCHF"
    combined = book(
        *(D(native[k]) * (D(fx[k]) if fx else 1) for k in ("bid", "ask")), at
    )
    fill = {
        "hora": at,
        "lado": side,
        "saldo": "@kraken:" + symbol,
        "unidades_minimas": units * SCALE,
        "bruto_centimos": gross,
        "comision_centimos": 5,
        "libro_chf": combined,
    }
    receipt = {
        "at": stamp(at),
        "side": side,
        "market_key": "kraken:" + symbol,
        "execution": "paper",
        "status": "filled",
        "source": "kraken · " + symbol + (" × Kraken USDCHF" if fx else ""),
        "quantity": str(units),
        "gross_chf": gross / 100,
        "fee_chf": 0.05,
        "price_chf": price,
        "book": combined,
        "native_book": native,
        "fx_book": fx,
    }
    return fill, receipt


def calculate(rows, held, mark, net):
    fills, receipts = {}, {}
    for i, (fill, raw) in enumerate(rows, 1):
        key = f"ampliados/{i}"
        fills[key], receipts[key] = fill, raw
    ep = {
        "referencias": list(fills),
        "unidades_abiertas": held * SCALE,
        "marca_centimos": mark,
        "resultado_neto_centimos": net,
    }
    return breakdown(ep, fills, receipts)


class EpisodeFX(unittest.TestCase):
    def test_both_legs_move_and_charge_spread_hand_calculation(self):
        buy = fixture("buy", 10, ("9", "11"), ("1.8", "2.2"), 2422, 24.2121)
        sell = fixture("sell", 20, ("11", "13"), ("2.0", "2.4"), 2198, 21.989)
        terms, unclassified = calculate([buy, sell], 0, 0, -234)
        expected = {
            "movimiento_nativo": F("4.2"),
            "movimiento_divisa": F("2.2"),
            "horquilla_nativa": F("4.2"),
            "horquilla_divisa": F("4.4"),
            "deslizamiento_modelado": F(".0231"),
            "redondeo_caja": F(".0169"),
            "lote_conversion": 0,
            "comision": F(".10"),
            "neto": F("-2.34"),
            "margen_por_interaccion_movimiento": F(".2"),
            "margen_por_interaccion_horquilla": F(".2"),
        }
        self.assertEqual(dict(terms), expected)
        self.assertEqual(unclassified, 0)
        self.assertEqual(
            split_product(F(12), F("2.2"), F(10), F(2), F(1)), (F("-4.2"), F("-2.2"))
        )

    def test_partial_sale_open_valuation_and_unrecognized_execution(self):
        buy = fixture("buy", 10, (10, 10), None, 2001, 10.005, units=2)
        sell = fixture("sell", 20, (9, 9), None, 899, 8.9955)
        last = fixture("sell", 25, (12, 12), None, 1100, 11)
        terms, count = calculate([buy, sell], 1, 1200, 88)
        self.assertEqual(terms["movimiento_nativo"], -2)
        self.assertEqual(terms["movimiento_divisa"], 0)
        self.assertEqual(terms["valoracion_pendiente_desde_ultima_orden"], 3)
        self.assertEqual((terms["neto"], count), (F(".88"), 0))
        closed, count = calculate([buy, sell, last], 0, 0, -17)
        self.assertEqual(closed["movimiento_nativo"], 1)
        self.assertEqual((count, closed["punta_a_caja_sin_desglose"]), (1, 1))
        with self.assertRaisesRegex(ValueError, "valoracion_final_ausente"):
            calculate([buy], 2, None, None)

    def test_settlement_freshness_identity_and_product(self):
        fill, receipt = fixture("buy", 200, (9, 11), (1, 1), 1101, 11.0055)
        for field in ("book", "fx_book", "native_book"):
            later = deepcopy(receipt)
            later[field]["received_at"] = 200.01
            with self.assertRaises(ValueError):
                observations(fill, later)
        bad_pair = deepcopy(receipt)
        bad_pair["native_book"]["ask"] = "11.1"
        with self.assertRaisesRegex(ValueError, "producto_de_libros"):
            observations(fill, bad_pair)
        with self.assertRaisesRegex(ValueError, "divisa_discrepante"):
            observations(fill, receipt | {"quote_currency": "EUR"})
        with self.assertRaisesRegex(ValueError, "recibo_discrepante"):
            observations(fill, receipt | {"quantity": "2"})

    def test_two_leg_lot_slippage_rounding_and_unknown_model(self):
        # Buy 1 base at 5.0000 USD. The first leg needs 5.0025 USD and the FX lot is 0.1 USD.
        fill, raw = fixture("buy", 200, (5, 5), (1, 1), 511, 5.10255)
        raw.update(
            execution_legs=2,
            fx_order={
                "market_key": "kraken:USDCHF",
                "side": "buy",
                "quantity": "5.1",
                "unrounded_quantity": "5.0025",
                "rounding_cost_currency": "0.0975",
                "fx_touch": "1",
                "settlement_chf": "5.10255",
                "rules": {
                    "quantity_step": "0.1",
                    "min_quantity": "1",
                    "min_quote": "1",
                    "catalog_observed_at": 190,
                },
            },
        )
        costs = model_costs(fill, raw, F(1), F(5), "USD")
        self.assertEqual(
            costs,
            {
                "deslizamiento_modelado": F(".00500125"),
                "lote_conversion": F(".09754875"),
                "redondeo_caja": F(".00745"),
            },
        )
        for mutation in ({"min_quote": "9"}, {"catalog_observed_at": 200.001}):
            bad = deepcopy(raw)
            bad["fx_order"]["rules"].update(mutation)
            self.assertEqual(
                model_costs(fill, bad, F(1), F(5), "USD"),
                {"punta_a_caja_sin_desglose": F(".11")},
            )
        with self.assertRaisesRegex(RuntimeError, "neto"):
            calculate([(fill, raw)], 1, 500, -30)


if __name__ == "__main__":
    unittest.main()
