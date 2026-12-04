import unittest
from decimal import Decimal
from unittest.mock import patch

from market_replay import episode_markouts as marks


class EpisodeMarkoutTests(unittest.TestCase):
    def setUp(self):
        self.case = {
            "at": 600,
            "market": "gate:TEST_USD",
            "receipt": {
                "at": "1970-01-01T00:10:00+00:00", "side": "buy", "market_key": "gate:TEST_USD",
                "source": "Gate · TEST_USD × Kraken USDCHF", "fx_book": {"bid": "0.91"},
                "native_book": {"bid": "99", "ask": "101", "bid_at": 599, "ask_at": 599, "received_at": 600},
            },
        }

    def test_one_opening_per_episode_even_if_position_is_open(self):
        eps = [
            {"referencias": ["ampliados/3", "ampliados/4"], "estado": "cerrado"},
            {"referencias": ["ampliados/8", "ampliados/10"], "estado": "abierto"},
            {"referencias": ["aporte/1", "ampliados/9"], "estado": "abierto"},
            {"referencias": ["núcleo/1"], "estado": "cerrado"},
        ]
        self.assertEqual(marks.first_receipts(eps), ([(3, "cerrado"), (8, "abierto")], {"aporte": 1, "núcleo": 1}))

    def test_first_grid_close_at_or_after_elapsed_horizon(self):
        self.assertEqual(marks.grid_close(600, 15), 1500)
        self.assertEqual(marks.grid_close(600.00001, 15), 1800)
        self.assertEqual(marks.grid_close(899.9, 15), 1800)

    def test_old_receipt_currency_from_its_recorded_route_and_time(self):
        self.assertEqual(marks.native_mid(self.case), Decimal(100))
        self.case["receipt"]["quote_currency"] = "CHF"
        self.assertIsNone(marks.native_mid(self.case))
        self.case["receipt"]["quote_currency"] = "USD"
        self.case["receipt"]["native_book"]["received_at"] = 601
        self.assertIsNone(marks.native_mid(self.case))
        del self.case["receipt"]["native_book"]["received_at"]
        self.assertIsNone(marks.native_mid(self.case))

    def test_manual_arithmetic_and_last_required_arrival(self):
        mid, target = marks.native_mid(self.case), 1500
        price = {"close_price": 99, "known": 1502}
        proof = {"close_price": 99, "traded": 1, "known": 1560}
        self.assertEqual(marks.classify(mid, target, 1600, price, proof), ("en_plazo", Decimal(-1)))
        self.assertEqual(marks.classify(mid, target, 1600, price, proof | {"known": 1560.1}), ("tardia", Decimal(-1)))
        self.assertEqual(marks.classify(mid, target, 1559, price, proof), ("sin_prueba_de_actividad", None))
        self.assertEqual(marks.classify(mid, target, 1499, price, proof), ("horizonte_posterior", None))

    def test_nontrading_missing_conflicting_and_future_bars_count_as_missing_evidence(self):
        price = {"close_price": 101, "known": 1500}
        proof = {"close_price": 101, "traded": 1, "known": 1501}
        for row, activity, expected in (
            (None, None, "sin_barra_conocida"),
            (price | {"known": 1498}, proof, "sin_barra_conocida"),
            (price, proof | {"traded": 0}, "sin_negociacion"),
            (price, None, "sin_prueba_de_actividad"),
            (price, proof | {"close_price": 99}, "sin_prueba_de_actividad"),
        ):
            self.assertEqual(marks.classify(Decimal(100), 1500, 1700, row, activity), (expected, None))

    def test_equal_episode_weight_and_empty_groups_have_no_estimate(self):
        data = {"snapshot_sha256": marks.SNAPSHOT_SHA, "corte_utc": "1970-01-01T04:00:00+00:00",
                "aperturas_excluidas": {}, "episodios": 3, "cases": []}
        for i, future_price in enumerate((98, 100, 104)):
            horizons = {}
            for h in marks.HORIZONS:
                target = marks.grid_close(self.case["at"], h)
                price = {"close_price": future_price, "known": target}
                horizons[str(h)] = {"bar": price, "activity": price | {"traded": 1}, "target": target}
            data["cases"].append(self.case | {"sequence": i, "estado": "abierto", "marks": horizons})
        report = marks.analyze(data)["horizontes_minutos"]["15"]["movimientos_pct"]
        self.assertEqual(report["en_plazo"], {"n": 3, "negativos": 1, "sin_cambio": 1, "positivos": 1, "mediana": 0.0})
        self.assertIsNone(report["tardia"]["mediana"])
        data["cases"][0]["marks"]["15"]["target"] += 300
        with self.assertRaises(ValueError):
            marks.analyze(data)

    def test_book_requires_two_fresh_sides_sizes_same_route_and_known_receipt(self):
        book = {"bid": "97", "ask": "99", "bid_size": "2", "ask_size": "3", "bid_at": 1498,
                "ask_at": 1499, "received_at": 1500}
        evidence = {"source": self.case["receipt"]["source"], "fx_book": {"bid": "0.91"},
                    "native_book": book, "recorded_at": 1502, "journal": "marca"}
        self.assertEqual(marks.qualified_book(self.case, evidence, 2000), (1500, Decimal(98)))
        for update in ({"bid_size": "0"}, {"ask_at": 1501}, {"received_at": 1499.99},
                       {"received_at": 1560.01}, {"bid_at": 1441}, {"bid": "101"}):
            self.assertIsNone(marks.qualified_book(self.case, evidence | {"native_book": book | update}, 2000))
        self.assertIsNone(marks.qualified_book(self.case, evidence | {"source": "otra plaza"}, 2000))
        self.assertIsNone(marks.qualified_book(self.case, evidence, 1501))
        later = book | {"received_at": 1510, "bid_at": 1508, "ask_at": 1509, "bid": "103", "ask": "105"}
        raw = [evidence | {"native_book": later, "recorded_at": 1511}, evidence, evidence]
        entries = {"cases": [self.case | {"sequence": 1}], "corte_utc": "1970-01-01T04:00:00+00:00"}
        dossier = {"entries": entries, "samples": [[1, raw]]}
        with patch.object(marks, "ENTRY_EVIDENCE_SHA", marks.digest(entries)):
            result = marks.bbo_coverage(dossier)
            self.assertEqual((result["con_marca"], result["mediana_pct"]), (1, -2))
            self.assertEqual(result["reloj_de_libro_documentado"]["con_marca"], 1)
            self.assertEqual(result["reloj_de_libro_documentado"]["mediana_pct"], -2)
            raw.append(evidence | {"native_book": book | {"ask": "100"}})
            result = marks.bbo_coverage(dossier)
            self.assertEqual((result["con_marca"], result["conflictos_en_primera_recepcion"]), (0, 1))
            self.assertIsNone(result["reloj_de_libro_documentado"]["mediana_pct"])


if __name__ == "__main__":
    unittest.main()
