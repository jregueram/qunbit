import unittest

from paper_trading.v2_market import SCALE
from scripts.attribution_frozen import attribute
from scripts.frozen_portfolio import compared


def book(mid, at):
    return {
        "bid": mid,
        "ask": mid,
        "mid": mid,
        "bid_at": at,
        "ask_at": at,
        "received_at": at,
        "source": "fixture/CHF",
    }


def event(dep, kind, gross, fee, at, price=None):
    return {
        "id": f"{at}-{dep}",
        "dep": dep,
        "market": dep.lstrip("@"),
        "kind": kind,
        "origin": "deposit" if kind == "funding" else "automatic",
        "at": at,
        "units": gross if dep == "CHF" else SCALE,
        "gross": gross,
        "fee": fee,
        "book": book(price, at) if price is not None else {},
    }


class FrozenAttribution(unittest.TestCase):
    def test_exact_paired_fill_effects_and_funding_are_separate_for_each_venue(self):
        gate, mexc = "@gate:A_USDT", "@mexc:AUSDT"
        marks = {gate: book("2", 98), mexc: book("0.5", 99)}
        initial = {"CHF": 1000, gate: 2 * SCALE, mexc: SCALE}
        live = {"CHF": 1306, gate: 2 * SCALE, mexc: 2 * SCALE}
        anchor = {"revision": {"equity": 1300}, "holdings": initial}
        cut = {
            "activos_necesarios": 2,
            "activos_valorados": 2,
            "libros": marks,
            "resultado": compared(live, initial, marks, 350, 1300),
            "aportaciones_centimos": 350,
            "efectivo_activo_centimos": 1306,
        }
        txns = [
            event(gate, "sell", 120, 3, 80, "1.25"),
            event(mexc, "buy", 60, 1, 86, "0.58"),
            event(gate, "funding", 100, 0, 90),
            event("CHF", "funding", 250, 0, 92),
            event(gate, "buy", 9000, 900, 101, "90"),
        ]
        result = attribute(anchor, cut, 100, txns)
        sell, buy, deposit, francs = result["recibos"]
        self.assertEqual(
            (
                sell["diferencia_centimos"],
                sell["ejecucion_frente_medio_centimos"],
                sell["movimiento_tras_ejecucion_centimos"],
            ),
            (-83, -5, -75),
        )
        self.assertEqual(buy["diferencia_centimos"], -11)
        self.assertEqual(
            (
                deposit["aportacion_frente_chf_centimos"],
                francs["aportacion_frente_chf_centimos"],
            ),
            (100, 0),
        )
        self.assertEqual(
            result["resultado"]["diferencia_real_menos_conservar_centimos"], 6
        )
        self.assertEqual(result["depositos"][gate]["diferencia_centimos"], 17)
        self.assertEqual(result["depositos"][mexc]["diferencia_centimos"], -11)
        self.assertEqual(result["comisiones_centimos"], 4)
        cut["resultado"]["real_paper_centimos"] += 1
        with self.assertRaisesRegex(ValueError, "patrimonios"):
            attribute(anchor, cut, 100, txns)
        cut["libros"][gate]["received_at"] = 101
        with self.assertRaisesRegex(ValueError, "vigentes"):
            attribute(anchor, cut, 100, txns)

    def test_roundtrip_without_end_market_never_invents_fill_level_valuation(self):
        dep = "@mexc:AUSDT"
        anchor = {"revision": {"equity": 500}, "holdings": {"CHF": 500}}
        cut = {
            "activos_necesarios": 0,
            "activos_valorados": 0,
            "libros": {},
            "resultado": compared({"CHF": 508}, {"CHF": 500}, {}, 0, 500),
        }
        result = attribute(
            anchor,
            cut,
            110,
            [event(dep, "buy", 100, 1, 80, "1"), event(dep, "sell", 110, 1, 90, "1.1")],
        )
        self.assertEqual(result["depositos"][dep]["diferencia_centimos"], 8)
        self.assertFalse(result["depositos"][dep]["asignacion_por_recibo_completa"])
        self.assertIsNone(result["recibos"][0]["diferencia_centimos"])
