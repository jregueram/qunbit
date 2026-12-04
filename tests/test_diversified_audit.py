"""Rebuild all frozen portfolios from raw bars using a separate cash/units ledger."""

import gzip
import hashlib
import itertools
import json
import math
import unittest
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_DOWN
from pathlib import Path
from statistics import covariance, fmean

ROOT = Path(__file__).resolve().parents[1]
WEEK = 604800
MARKETS = ("XBTCHF", "ETHCHF", "PAXGUSD", "USDCHF")
ASSETS = ("BTC", "ETH", "PAXG")
LIMITS = (D(".1"), D(".1"), D(".3"))
ATOM = D(".00000001")


def epoch(text):
    return int(datetime.fromisoformat(text).timestamp())


def decisions(history, current):
    flags = [h[-1] > sum(h) / len(h) for h in history]
    returns = [
        [math.log(y / x) for x, y in itertools.pairwise(map(float, h))] for h in history
    ]
    means = list(map(fmean, returns))
    cov = [[covariance(u, v) for u in returns] for v in returns]
    best = None
    for bits in itertools.product((0, 1), repeat=3):
        if any(on and not allowed for on, allowed in zip(bits, flags)):
            continue
        w = [float(on * cap) for on, cap in zip(bits, LIMITS)]
        mean = sum(x * m for x, m in zip(w, means))
        var = sum(w[i] * w[j] * cov[i][j] for i in range(3) for j in range(3))
        switch = sum(
            abs(v - float(old)) * (1.006**n - 1)
            for v, old, n in zip(w, current, (1, 1, 2))
        )
        score = -4 * mean + 6 * var + switch
        index = sum(bit << i for i, bit in enumerate(bits))
        if best is None or (score, index) < best[:2]:
            best = (score, index, [n * cap for n, cap in zip(bits, LIMITS)])
    return [on * cap for on, cap in zip(flags, LIMITS)], best[1], best[2]


class IndependentDiversifiedAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = json.loads((ROOT / "docs/DIVERSIFIED_STUDY.json").read_bytes())
        raw = gzip.decompress(
            (ROOT / "docs/DIVERSIFIED_INPUT_2026-11-30.json.gz").read_bytes()
        )
        cls.inputs = json.loads(raw)
        enc = lambda x: json.dumps(
            x, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        assert hashlib.sha256(enc(cls.inputs)).hexdigest() == cls.report["sha256_input"]
        cls.series = {}
        for pair in MARKETS:
            src = cls.inputs[pair]
            assert (
                src["pair"] == pair
                and hashlib.sha256(enc(src["candles"])).hexdigest() == src["digest"]
            )
            cls.series[pair] = {
                r[0]: [D(str(r[i])) for i in (1, 4, 6)] for r in src["candles"]
            }
        all_times = set.intersection(*(set(rows) for rows in cls.series.values()))
        cutoff = epoch("2026-12-01T00:00:00+00:00")
        timeline = sorted(t for t in all_times if t + WEEK <= cutoff)
        start = next(
            t for t in timeline[40:] if t >= epoch("2021-01-01T00:00:00+00:00")
        )
        cls.times = [t for t in timeline if t >= start]
        assert all(t - WEEK in all_times for t in cls.times)

    def price(self, j, at, col):
        direct = self.series[MARKETS[j]][at][col]
        return direct if j < 2 else direct * self.series["USDCHF"][at][col]

    def check_run(self, policy, rate, reported):
        cash = initial = D(10000)
        pos = [D(0)] * 3
        attribution = [D(0)] * 3
        closes, all_marks = [initial], [initial]
        annual = {}
        fees = drag = D(0)
        observed = defaultdict(dict)
        for fill in reported["receipts"]:
            key = (epoch(fill["priced_at"]), fill["field"])
            self.assertNotIn(fill["asset"], observed[key])
            observed[key][fill["asset"]] = fill
        orders, reported_decisions = (
            {},
            {epoch(r["decision_at"]): r for r in reported["decisions"]},
        )

        def nav(at, col):
            return cash + sum(q * self.price(i, at, col) for i, q in enumerate(pos))

        def settle(wanted, at, col, field):
            nonlocal cash, fees, drag
            seen = observed.pop((at + (WEEK if col else 0), field), {})
            order_ids = sorted(range(3), key=lambda j: wanted[j] > 0)
            for j in order_ids:
                qty = wanted[j]
                tick = self.series[MARKETS[j]][at][col]
                direction = 1 if qty >= 0 else -1
                leg = 1 + direction * rate
                qty_cap = self.series[MARKETS[j]][at - WEEK][2] * D(".01")
                if j == 2:
                    qty_cap = min(
                        qty_cap,
                        self.series["USDCHF"][at - WEEK][2] * D(".01") / (tick * leg),
                    )
                if direction == 1:
                    qty_cap = min(
                        qty_cap,
                        cash / (self.price(j, at, col) * leg ** (2 if j == 2 else 1)),
                    )
                else:
                    qty_cap = min(qty_cap, pos[j])
                q = (
                    min(abs(qty), qty_cap).quantize(ATOM, rounding=ROUND_DOWN)
                    * direction
                )
                if q == 0:
                    self.assertNotIn(ASSETS[j], seen)
                    continue
                receipt = seen.pop(ASSETS[j])
                self.assertLessEqual(abs(D(str(receipt["units"])) - q), ATOM)
                self.assertEqual(receipt["execution_legs"], 2 if j == 2 else 1)
                if field == "open":
                    self.assertEqual(epoch(receipt["decision_at"]), at - WEEK)
                # Settle an explicit USD intermediate for PAXG, then translate fees to CHF.
                quote_volume = abs(q) * tick
                fees_chf = quote_volume * D(".004")
                settled = q * tick * leg
                if j == 2:
                    fx = self.series["USDCHF"][at][col]
                    self.assertLessEqual(
                        abs(settled), self.series["USDCHF"][at - WEEK][2] * D(".01")
                    )
                    fees_chf = (fees_chf + abs(settled) * D(".004")) * fx
                    settled *= fx * leg
                friction = settled - q * self.price(j, at, col)
                self.assertAlmostEqual(
                    float(fees_chf), receipt["modeled_fee_chf"], places=3
                )
                self.assertAlmostEqual(
                    float(friction), receipt["friction_chf"], places=3
                )
                cash -= settled
                pos[j] += q
                attribution[j] -= settled
                fees += fees_chf
                drag += friction
            self.assertFalse(seen)

        for i, t in enumerate(self.times):
            if t in orders:
                settle(orders.pop(t), t, 0, "open")
            if i % 4 == 0:
                previous = t - WEEK
                base = nav(previous, 1)
                current = [
                    q * self.price(j, previous, 1) / base for j, q in enumerate(pos)
                ]
                history = [
                    [self.price(j, t - WEEK * k, 1) for k in range(40, 0, -1)]
                    for j in range(3)
                ]
                trend, state, exact = decisions(history, current)
                wanted = (
                    trend
                    if policy == "trend"
                    else exact
                    if policy == "classical_exact"
                    else LIMITS
                    if i == 0
                    else None
                )
                if wanted is not None:
                    item = reported_decisions.pop(t)
                    self.assertEqual(epoch(item["known_through"]), t)
                    self.assertEqual(epoch(item["intended_open"]), t + WEEK)
                    self.assertEqual(item["exact_state"], state)
                    self.assertEqual([D(str(x)) for x in item["weights"]], list(wanted))
                    orders[t + WEEK] = [
                        w * base / self.price(j, previous, 1) - pos[j]
                        if (w == 0 and pos[j] > 0) or abs(current[j] - w) >= D(".02")
                        else D(0)
                        for j, w in enumerate(wanted)
                    ]
            all_marks.append(nav(t, 0))
            if t == self.times[-1]:
                settle([-q for q in pos], t, 1, "close")
            eq = nav(t, 1)
            year = str(datetime.fromtimestamp(t + WEEK - 1, timezone.utc).year)
            annual.setdefault(year, [closes[-1], eq])[1] = eq
            closes.append(eq)
            all_marks.append(eq)
        self.assertFalse(observed or reported_decisions)
        self.assertEqual(pos, [0, 0, 0])
        self.assertAlmostEqual(float(cash - initial), reported["net_chf"], delta=0.02)
        self.assertAlmostEqual(float(fees), reported["modeled_fee_chf"], delta=0.02)
        self.assertAlmostEqual(
            float(drag - fees), reported["modeled_spread_slippage_chf"], delta=0.02
        )
        for key, pair in annual.items():
            rec = reported["annual"][key]
            self.assertAlmostEqual(float(pair[0]), rec["opening_chf"], delta=0.02)
            self.assertAlmostEqual(float(pair[1]), rec["closing_chf"], delta=0.02)
        for j, k in enumerate(ASSETS):
            self.assertAlmostEqual(
                float(attribution[j]), reported["net_chf_by_asset"][k], delta=0.02
            )
        for marks, key in (
            (closes, "max_close_drawdown_pct"),
            (all_marks, "max_open_and_close_drawdown_pct"),
        ):
            high = marks[0]
            worst = D(0)
            for value in marks:
                high = max(high, value)
                worst = max(worst, 100 * (1 - value / high))
            self.assertAlmostEqual(float(worst), reported[key], delta=0.0003)
        return closes

    def test_six_frozen_books_and_all_receipts_match_independent_eight_state_valuation(
        self,
    ):
        self.assertEqual(len(self.times), self.report["evaluated_weeks"])
        self.assertEqual(epoch(self.report["liquidation"]), self.times[-1] + WEEK)
        for stress, results in self.report["scenarios"].items():
            for name, r in results.items():
                with self.subTest(stress=stress, policy=name):
                    self.check_run(name, D(stress) / 10000, r)

    def test_paxg_buy_respects_previous_week_usd_volume_including_the_first_leg(self):
        from market_replay.diversified_study import simulate

        start = epoch("2021-01-07T00:00:00+00:00")
        timeline = [start + n * WEEK for n in range(-40, 4)]
        series = {
            pair: {
                t: (1.0, 1.0, 1e8) if pair == "USDCHF" else (100.0, 100.0, 1e8)
                for t in timeline
            }
            for pair in MARKETS
        }
        series["USDCHF"][start] = (1.0, 1.0, 1000.0)
        run = simulate(series, timeline, "passive", 0.006)
        fill = next(
            r for r in run["receipts"] if r["asset"] == "PAXG" and r["units"] > 0
        )
        actual_fx_usd = fill["units"] * 100 * 1.006
        self.assertLessEqual(actual_fx_usd, 10)
        self.assertGreater(actual_fx_usd, 9.9999)
