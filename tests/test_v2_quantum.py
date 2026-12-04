import cmath
from copy import deepcopy
from decimal import Decimal
import math
from importlib.util import find_spec
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agents.quantum_allocation import TARGETS, allocation, assess, buy_cap
from engines.quantum.tournament import probabilities
from paper_trading.v2_market import PAIRS, stamp


END = 1_800_000_000


def bars(prices):
    return [(END - (len(prices) - 1 - i) * 300, p, END) for i, p in enumerate(prices)]


class QuantumExposure(unittest.TestCase):
    @unittest.skipUnless(
        find_spec("qiskit_aer"), "Requiere el entorno opcional de Qiskit Aer"
    )
    def test_qiskit_aer_independent_backend(self):
        from qiskit import QuantumCircuit, transpile
        from qiskit.circuit.library import DiagonalGate
        from qiskit_aer import AerSimulator

        backend = AerSimulator(method="statevector")
        observed_caps = set()
        for drift in (-0.01, -0.003, 0, 0.001, 0.004, 0.008, 0.01):
            seq = []
            price = 100
            for i in range(32):
                price *= 1 + drift + (0.008 if i % 2 else -0.008)
                seq.append(price)
            row = assess(bars(seq), END)
            circuit = QuantumCircuit(3)
            circuit.h(range(3))
            phases = [cmath.exp(-1j * row["gamma"] * e) for e in row["energies"]]
            circuit.append(DiagonalGate(phases), [0, 1, 2])
            circuit.rx(2 * row["beta"], [0, 1, 2])
            circuit.save_probabilities()
            measured = (
                backend.run(transpile(circuit, backend))
                .result()
                .data()["probabilities"]
            )
            for actual, expected in zip(measured, row["probabilities"], strict=True):
                self.assertAlmostEqual(actual, expected, places=12)
            observed_caps.add(row["max_buy_target_pct"])
        self.assertTrue({0,12}<=observed_caps<=set(TARGETS))
        self.assertEqual(len(row["probabilities"]),8)

    def test_interference_matches_independent_dense_mixer_and_flat_controls(self):
        # Independent tensor-product matrix element by Hamming distance, no gate loop.
        e = [0.0, -0.2, 0.4, 0.9]
        for gamma, beta in [(0, 0.28), (0.8, 0), (1.2, 0.38), (5.0, 0.72)]:
            p = probabilities(e, 2, gamma, beta)
            for dest in range(4):
                amplitude = 0j
                for src in range(4):
                    d = (src ^ dest).bit_count()
                    amplitude += (
                        0.5
                        * cmath.exp(-1j * gamma * e[src])
                        * (-1j * math.sin(beta)) ** d
                        * math.cos(beta) ** (2 - d)
                    )
                self.assertAlmostEqual(p[dest], abs(amplitude) ** 2, places=13)
            self.assertAlmostEqual(sum(p), 1, places=13)
            if not gamma or not beta:
                self.assertTrue(all(abs(v - 0.25) < 1e-13 for v in p))
            else:
                self.assertGreater(max(p) - min(p), 0.05)

    def test_distinct_inputs_change_actual_exposure_and_replay(self):
        from paper_trading.v2_opportunities import scan
        from tests.test_v2_engine import Frames

        prices = [100 * 1.01**i for i in range(32)]
        for prices_in, target in [(prices, 12), (prices[::-1], 0), ([100] * 32, 0)]:
            raw = dict(
                source="fixture CHF", asof=stamp(END + 1), bars={"BTC": bars(prices_in)}
            )
            _, report = allocation(raw)
            self.assertEqual(report, allocation(deepcopy(raw))[1])
            row = report["allocation"]["assets"]["BTC"]
            self.assertEqual(row["max_buy_target_pct"], target)
            self.assertEqual(
                row["max_buy_target_pct"], TARGETS[int(row["measured_state"], 2)]
            )
            self.assertEqual(row["observations"], 32)
            self.assertAlmostEqual(sum(row["probabilities"]), 1)
            self.assertLessEqual(row["expected_energy"], sum(row["energies"]) / len(TARGETS))
        # A prospective positive technical decision can only use target sizes authorized
        # by the circuit. Its ordinary net-cost test and all reductions stay independent.
        feed = Frames()
        book = feed.snapshot()["BTC"]
        context = dict(
            now=END,
            signal="buy",
            cash_chf=10_000,
            equity_chf=10_000,
            held_units=0,
            can_buy=True,
        )
        path = [float(book.mid) * (0.80 + 0.005 * i) for i in range(32)]
        for target in TARGETS:
            found = scan("BTC", path, book, max_buy_target_pct=target, **context)
            if target:
                self.assertEqual(found["selected"]["target_pct"], target)
            else:
                self.assertIsNone(found["selected"])
                self.assertGreater(found["rejected"]["quantum"], 0)
        context.update(signal="sell", held_units=0.01)
        exit_book = scan(
            "BTC", list(reversed(path)), book, max_buy_target_pct=0, **context
        )
        self.assertEqual(exit_book["selected"]["side"], "sell")

    def test_fail_closed_on_late_future_missing_stale_or_gapped_bars(self):
        rows = bars([90, 92, 94, 96])
        broken = [
            rows[:2],
            rows[:-1] + [(END, 96, END + 1)],
            rows[0:1] + rows[2:],
            rows[:-1] + [(END + 300, 96, END + 300)],
        ]
        for series in broken:
            self.assertEqual(assess(series, END)["direction"], "abstain")
        self.assertEqual(assess(rows, END + 330)["direction"], "abstain")
        _, metrics = allocation(
            dict(source="fixture", asof=stamp(END), bars={"BTC": rows})
        )
        op = metrics["allocation"]
        self.assertEqual(buy_cap(op, "BTC", END + 329), 12)
        self.assertEqual(buy_cap(op, "BTC", END + 330), 0)
        self.assertEqual(buy_cap({}, "BTC", END), 0)

    def test_role_suspension_denies_entry_and_preserves_audited_exits(self):
        from agents.registry import Registry
        from paper_trading.v2_engine import Engine
        from tests.test_v2_engine import Frames

        with tempfile.TemporaryDirectory() as tmp:
            feed = Frames()
            registry = Registry(Path(tmp) / "agents.sqlite3")
            engine = Engine(tmp, registry, feed=feed, clock=lambda: feed.now)
            with patch.object(registry, "news", return_value={"fresh": True}):
                engine.step()
                registry.suspend(7, True)
                feed.now += 1
                flat = engine.step()
                self.assertEqual(flat["fill_count"], 0)
                self.assertTrue(
                    all(s["rejected"]["quantum"] for s in flat["screen"].values())
                )
                registry.suspend(7, False)
                feed.now += 1
                engine.step()  # prior report was suspended
                feed.now += 1
                opened = engine.step()
                self.assertEqual(opened["fill_count"], 4)
                self.assertEqual(set(opened["quantum"]["assets"]), set(PAIRS))
                self.assertEqual(opened["quantum"]["signal_cycle"], opened["cycle"] - 1)
                self.assertTrue(
                    all(o["quantum_buy_cap_pct"] == 12 for o in opened["orders"])
                )
                registry.suspend(7, True)
                feed.now += 16
                # Market falls below the five-minute history, inducing a technical
                # sell signal observed at this cycle and consumed only on the next.
                for a in PAIRS:
                    feed.mid[a] *= Decimal(".88")
                engine.step()
                feed.now += 1
                closed = engine.step()
                self.assertTrue(any(o["side"] == "sell" for o in closed["orders"]))
                self.assertTrue(
                    all(
                        o["quantum_buy_cap_pct"] is None
                        for o in closed["orders"]
                        if o["side"] == "sell"
                    )
                )
