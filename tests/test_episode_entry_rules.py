import copy
import json
import unittest

from agents.quantum_allocation import MODEL_NAME, TARGETS
from engines.quantum.physical import digest
from market_replay.episode_entry_rules import addition_class, identify, summarize
from paper_trading.universe_strategy import automatic_id
from paper_trading.v2_market import SCALE


def buy_decision():
    market = "gate:BOX_USDT"
    source = "gate · BOX_USDT · cierres 5 min en USDT"
    bars = [[300, 10.0, 301.0], [600, 10.0, 601.0], [900, 10.0, 901.0]]
    prefix = [MODEL_NAME, 2, list(TARGETS)]
    book = {
        "bid": "11",
        "ask": "11",
        "bid_at": 905.0,
        "ask_at": 905.0,
        "received_at": 906.0,
    }
    fp = digest([*prefix, market, source, bars])
    request = automatic_id(market, fp, "buy")
    signal = {
        "rule": "momentum",
        "window": 3,
        "rule_edge_pct": 10.0,
        "quote_currency": "USDT",
        "source": source,
        "native_book": book,
        "last_closes": [
            {"close_at": k[0], "price": k[1], "known_at": k[2]} for k in bars
        ],
    }
    vote = {
        "asset": market,
        "side": "buy",
        "decision_at": 910.0,
        "expires_at": 920.0,
        "data_at": 900.0,
        "input_hash": fp,
        "veto": False,
        "signal_evidence": signal,
    }
    receipt = {
        "order_id": "M-" + request,
        "id": "M-" + request,
        "quote_currency": "USDT",
        "committee": vote,
        "quantum": None,
    }
    fill = {
        "market_key": market,
        "request_id": request,
        "at": 911.0,
        "origin": "automatic",
        "side": "buy",
    }
    attempt = {
        "id": request,
        "market": market,
        "side": "buy",
        "status": "executed",
        "at": 911.0,
        "receipt": json.dumps(vote),
        "job": None,
    }
    proof = {
        "version": 1,
        "hash_origin": "decision",
        "route": "extended",
        "asset": market,
        "source": source,
        "input_hash": fp,
        "hash_prefix": prefix,
        "bars": bars,
        "rule": "momentum",
        "edge_pct": 10.0,
        "window": 3,
        "book": book,
        "decision_at": 910.0,
        "filled_at": 911.0,
        "order_id": "M-" + request,
        "quote": "USDT",
    }
    return fill, receipt, attempt, proof


def three_fills():
    return {
        "net": -15,
        "move": 0,
        "events": [
            {
                "ref": "b1",
                "at": 1,
                "side": "buy",
                "qty": SCALE,
                "mid": 10,
                "gross": 1000,
                "fee": 5,
                "decision": ("sin_regla", None),
            },
            {
                "ref": "b2",
                "at": 2,
                "side": "buy",
                "qty": SCALE,
                "mid": 12,
                "gross": 1200,
                "fee": 5,
                "decision": ("regla_reproducida", "momentum/3"),
            },
            {
                "ref": "s1",
                "at": 5,
                "side": "sell",
                "qty": 2 * SCALE,
                "mid": 11,
                "gross": 2200,
                "fee": 5,
            },
        ],
    }


class EntryDecisions(unittest.TestCase):
    def test_hash_book_and_receipts_reproduce_opening(self):
        self.assertEqual(identify(*buy_decision()), ("regla_reproducida", "momentum/3"))

    def test_physical_receipt_carries_same_vote_and_job(self):
        fill, r, a, p = buy_decision()
        r["quantum"] = {"committee": r["committee"], "job_id": "physical"}
        a.update(job="physical", receipt=json.dumps(r["quantum"]))
        self.assertEqual(identify(fill, r, a, p)[1], "momentum/3")
        a["job"] = "previous"
        self.assertIsNone(identify(fill, r, a, p)[1])

    def test_mismatch_identity_chronology_and_reproducibility(self):
        cases = [
            (0, "origin", "manual"),
            (0, "side", "sell"),
            (1, "id", "another"),
            (2, "market", "other:BOX_USDT"),
            (2, "id", "other"),
            (2, "at", 909.0),
            (2, "at", 912.0),
            (2, "status", "pending"),
            (2, "receipt", "{}"),
            (2, "receipt", "malformed"),
            (3, "filled_at", 912.0),
            (3, "route", "core"),
            (3, "window", 2),
            (3, "quote", "EUR"),
            (
                3,
                "book",
                {
                    "bid": "10.9",
                    "ask": "11.1",
                    "bid_at": 905.0,
                    "ask_at": 905.0,
                    "received_at": 906.0,
                },
            ),
        ]
        for i, key, value in cases:
            with self.subTest(i=i, key=key, value=value):
                args = list(buy_decision())
                args[i] = {**args[i], key: value}
                self.assertIsNone(identify(*args)[1])

    def test_vote_data_and_signal_must_precede_fill(self):
        for key, value in (
            ("data_at", 910.5),
            ("expires_at", 911.0),
            ("decision_at", 911.1),
            ("veto", True),
            ("side", "sell"),
            ("asset", "other:BOX_USDT"),
            ("input_hash", "wrong"),
        ):
            with self.subTest(key=key):
                fill, r, a, p = buy_decision()
                r["committee"][key] = value
                a["receipt"] = json.dumps(r["committee"])
                self.assertIsNone(identify(fill, r, a, p)[1])

    def test_hash_alone_cannot_identify_rule_and_missing_hash_is_distinct(self):
        fill, r, a, p = buy_decision()
        r["committee"].pop("signal_evidence")
        for expected in ("sin_regla_con_huella", "sin_regla_ni_huella"):
            a["receipt"] = json.dumps(r["committee"])
            self.assertEqual(identify(fill, r, a, p), (expected, None))
            r["committee"].pop("input_hash", None)

    def test_persisted_signal_must_match_the_proof(self):
        fill, r, a, p = buy_decision()
        signal = r["committee"]["signal_evidence"]
        signal["last_closes"][-1]["price"] = 9.5
        a["receipt"] = json.dumps(r["committee"])
        self.assertEqual(
            identify(fill, r, a, p), ("entradas_distintas_de_la_decision", None)
        )
        self.assertEqual(
            identify(fill, r, a, None), ("regla_sin_entradas_reproducibles", None)
        )

    def test_addition_labels_preserve_opening(self):
        for seq, expected in [
            ([None, "m/3"], "apertura_sin_acreditar"),
            (["m/3"], "una_compra_acreditada"),
            (["m/13", "m/13", "m/8"], "adicion_con_otra_regla"),
            (["m/3", None], "adicion_sin_acreditar"),
            (["m/3", "m/3"], "adiciones_misma_regla"),
        ]:
            self.assertEqual(addition_class(seq), expected)

    def test_independent_arithmetic_and_partial_coverage(self):
        report = summarize([three_fills()])
        closed = report["por_regla_de_apertura"]["sin_acreditar"]
        self.assertEqual(
            closed,
            {
                "episodios": 1,
                "compras": 2,
                "ventas": 1,
                "nominal_compras_centimos": 2200,
                "antes_comision_centimos": 0,
                "comisiones_centimos": 15,
                "movimiento_a_medios_chf": 0,
                "exposicion_chf_segundos": 82,
                "neto_centimos": -15,
            },
        )
        self.assertEqual(report["compras_reproducidas_por_regla"], {"momentum/3": 1})
        self.assertEqual(report["por_adicion"], {"apertura_sin_acreditar": closed})

    def test_reject_bad_balance_chronology_and_duplicate_receipts(self):
        for change in (
            lambda c: c.update(net=0),
            lambda c: c.update(move=10),
            lambda c: c["events"][-1].update(qty=SCALE),
            lambda c: c["events"][-1].update(at=1),
            lambda c: c["events"][-1].update(ref="b1"),
        ):
            case = copy.deepcopy(three_fills())
            change(case)
            with self.assertRaises(ValueError):
                summarize([case])
