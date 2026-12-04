import json
import unittest
from fractions import Fraction

from market_replay.episode_btc_quote import (
    START,
    benchmark,
    candle_url,
    page_candles,
    price_at,
    product_status,
    product_url,
    windows,
)
from paper_trading.v2_market import SCALE


def reply(url, body, status=200):
    return {"url": url, "body": json.dumps(body), "status": status}


class CoinbaseEpisodeReference(unittest.TestCase):
    def test_explicit_pair_no_alias_and_no_fabricated_absence(self):
        url = product_url("USDT")
        for supplied, expected in (
            ("USDT", "identificado"),
            ("USD", "identidad_distinta"),
            ("USDC", "identidad_distinta"),
        ):
            r = reply(
                url,
                {
                    "id": "BTC-" + supplied,
                    "base_currency": "BTC",
                    "quote_currency": supplied,
                },
            )
            self.assertEqual(product_status("USDT", r), expected)
        self.assertEqual(
            product_status("USDT", reply(url, {"message": "NotFound"}, 404)),
            "producto_ausente",
        )
        with self.assertRaises(ValueError):
            product_status("USDT", reply(url, {"message": "temporary"}, 503))
        with self.assertRaises(TypeError):
            product_status("USDT", reply(url, [], 404))

    def test_window_excludes_neighbor_rows_detects_bad_ohlcv_and_gaps(self):
        start, end = START, START + 120
        url = candle_url("USD", start, end)
        good = [START, 100, 103, 101, 102.5, 0.1]
        before = [START - 60, 100, 103, 101, 102.5, 0.02]
        after = [end, 100, 103, 101, 103, 1]
        bars = page_candles(reply(url, [after, good, before]), url, start, end)
        self.assertEqual(list(bars), [start])
        self.assertEqual(bars[start][3], Fraction("102.5"))
        for bad in (
            [good, good],
            [before, good],
            [[start + 1, 100, 103, 101, 103, 1]],
            [[start, 100, 103, 102, 105, 1]],
            [[start, 100, 103, 102, 101, -1]],
            [[start, 100, 103, 102, 101]],
            [[start, 0, 103, 102, 101, 1]],
        ):
            with self.assertRaises(ValueError):
                page_candles(reply(url, bad), url, start, end)
        with self.assertRaises(ValueError):
            page_candles(reply(url + "other", [good]), url, start, end)
        bins = windows()
        self.assertTrue(all(b - a <= 299 * 60 for a, b in bins))
        self.assertEqual([b for a, b in bins[:-1]], [a for a, b in bins[1:]])

    def test_only_immediately_prior_completed_bucket_and_exact_quote_fx(self):
        # A fill at minute boundary uses the just-ended minute; any future intraminute tick is irrelevant.
        index = {
            "USD": (
                "identificado",
                {START: (100, 100, 100, 100, 1), START + 60: (102, 102, 102, 102, 0)},
            ),
            "USDT": ("producto_ausente", {}),
        }
        self.assertEqual(
            price_at(index, "USD", START + 60, Fraction("0.8")), (80, "cubierto")
        )
        self.assertEqual(
            price_at(
                index, "USD", Fraction(START + 120) - Fraction(".001"), Fraction("0.8")
            ),
            (80, "cubierto"),
        )
        self.assertEqual(
            price_at(index, "USD", START + 120, Fraction("0.8")),
            (None, "minuto_sin_volumen"),
        )
        self.assertEqual(
            price_at(index, "USD", START + 180, Fraction("0.8")),
            (None, "falta_minuto_anterior"),
        )
        self.assertEqual(
            price_at(index, "USDT", START + 60, 1), (None, "producto_ausente")
        )
        self.assertEqual(price_at(index, "USD", START, 1), (None, "fuera_del_archivo"))
        with self.assertRaises(ValueError):
            price_at(index, "USD", START + 60, 0)

    def test_equal_funding_in_chf_complete_and_partial_not_pooled(self):
        # Same notional of CHF 20 at entry. BTC is 50 CHF initially and 55 CHF at exit, so it gains CHF 2.
        t = START + 60
        b1 = "b1"
        s1 = "s1"
        b2 = "b2"
        m2 = "m2"
        s2 = "s2"

        def case(events, move, net):
            return {"events": events, "move": str(move), "net_cents": net}

        closed = case(
            [[b1, t, "buy", 2 * SCALE, "10"], [s1, t + 60, "sell", 2 * SCALE, "9"]],
            -2,
            -210,
        )
        partial = case(
            [
                [b2, t, "buy", SCALE, "10"],
                [m2, t + 60, "buy", SCALE, "11"],
                [s2, t + 120, "sell", 2 * SCALE, "11"],
            ],
            1,
            80,
        )
        books = {
            "USD": (
                "identificado",
                {START: (100, 100, 100, 100, 2), START + 60: (110, 110, 110, 110, 3)},
            )
        }
        fx = {key: ("USD", Fraction(".5")) for key in (b1, s1, b2, m2, s2)}
        result = benchmark([closed, partial], fx, books)
        self.assertEqual(result["primario_episodios_completos"]["btc_chf"], 2)
        self.assertEqual(
            result["primario_episodios_completos"]["activo_menos_btc_chf"], -4
        )
        self.assertEqual(result["costes_activo_episodios_completos_chf"], 0.1)
        self.assertEqual(result["subtotal_intervalos_cubiertos"]["btc_chf"], 3)
        self.assertEqual(result["completos_por_divisa"], {"USD": 1})
        self.assertEqual(result["neto_paper_excluido_centimos"], 80)
