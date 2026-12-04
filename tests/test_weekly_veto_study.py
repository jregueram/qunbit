import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.verdicts import readonly
from engines.quantum.physical import ASYNC_PAPER
from paper_trading.entry_calibration import HORIZON
from paper_trading.market_orders import converted
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, stamp
from paper_trading.weekly_veto_study import report
from tests.test_v2_engine import Advisor, Frames


class WeeklyShadowTest(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.dir = Path(area.name)
        self.feed = Frames()
        self.start = self.feed.now
        self.engine = Engine(
            self.dir, Advisor(), feed=self.feed, clock=lambda: self.feed.now
        )
        self.registry = Mock()
        self.registry.quantum_profile = ASYNC_PAPER
        self.registry.signals.return_value = {"BTC": "hold"}
        self.registry.quantum.return_value = {}
        self.registry.committee_for_external.return_value = {"veto": False, "factor": 1}
        self.engine.registry = self.registry
        self.engine.cost_guard = True
        self.engine.diversified = SimpleNamespace(
            buy_policy=lambda *_: {
                "source": "weekly_crypto_regime",
                "allow": False,
                "known": self.start - 50,
                "expires": self.start + 8 * 86400,
            }
        )
        self.engine.universe = SimpleNamespace(
            lookup=lambda key, now: self.sample(key)["row"]
        )
        self.worker = UniverseStrategy(self.engine, clock=lambda: self.feed.now)
        self.market = "gate:DOGE_USDT"
        self.wallet = self.dir / "paper_v2.sqlite3"

    def sample(self, key, native_mid=114, *, min_quote="1"):
        venue, market = key.split(":")
        base = market.split("_")[0]
        t = self.feed.now
        end = int(t // 300) * 300
        q = D(str(native_mid))
        n = Book(q - D(".005"), q + D(".005"), D(100), D(100), t, t, t)
        fx = Book(D(".91"), D(".9101"), D(20000), D(20000), t, t, t)
        row = {
            "venue": venue,
            "market_id": market,
            "market_key": key,
            "base": base,
            "quote": "USDT",
            "asset_class": "crypto",
            "manual_available": True,
            "quantity_step": "0.001",
            "min_quantity": "0.001",
            "min_quote": min_quote,
        }
        meta = {
            **row,
            "source": "libro de prueba × Kraken USDTCHF",
            "native_depth": n.record(),
            "fx_depth": fx.record(),
            "fx_rules": {"quantity_step":"0.00000001","min_quantity":"5","min_quote":"0.5"},
        }
        return {
            "row": row,
            "bars": [(end - 300 * (31 - i), 82 + i, t) for i in range(32)],
            "source": "velas de prueba",
            "native": n.mid,
            "book": converted(n, fx),
            "trade_activity": [1] * 5,
            "audit_depth": meta,
        }

    def run_cycle(self, samples, **overrides):
        results = {}
        state = {
            "signal_cycle": "c",
            "signal_asof": stamp(self.feed.now),
            "asof": stamp(self.feed.now),
            "halted": False,
            "news_gate": {"fresh": True},
            "equity_chf": 10000,
            "cash_chf": 10000,
            **overrides,
        }
        with (
            patch.object(self.engine, "state", return_value=state),
            patch.object(self.worker, "prime", side_effect=AssertionError("QPU")),
            patch.object(self.worker, "consider", side_effect=AssertionError("order")),
            patch.object(
                self.engine.market_orders,
                "preview",
                side_effect=AssertionError("preview"),
            ),
        ):
            self.worker.evaluate(samples, results, {})
        return results

    def test_external_candidate_sizes_from_current_spendable_chf(self):
        sample = self.sample(self.market)
        regime = {"allow": True, "cap_pct": 12, "crypto_cap_pct": 20}
        state = {"cash_chf": 6000, "equity_chf": 10000, "signal_cycle": "c",
                 "aggregate_risk": {"spendable_chf": 32, "directional_crypto_chf": 0},
                 "news_gate": {"fresh": True}}
        with patch("paper_trading.universe_strategy.scan",
                   return_value={"selected": None, "candidates": 0, "unique_feasible": 0,
                                 "rejected": {}}) as screen:
            self.worker._candidate(self.market, sample, state, self.feed.now, None, {},
                                   "buy", True, regime, {})
        self.assertEqual(screen.call_args.kwargs["cash_chf"], D(32))

    def test_real_entry_route_preserves_operator_and_quota_and_policy(self):
        with closing(readonly(self.wallet)) as db:
            before = {
                table: list(map(tuple, db.execute(f"SELECT * FROM {table}")))
                for table in (
                    "wallet",
                    "risk_sessions",
                    "market_used_levels",
                    "market_fills",
                    "fills",
                )
            }
        key = self.market
        result = self.run_cycle({key: self.sample(key)})
        self.assertEqual(result[key]["status"], "weekly_regime_protection")
        self.assertNotIn("_weekly_study", result[key])
        self.registry.physical.request.assert_not_called()
        self.registry.physical.prepare.assert_not_called()
        self.run_cycle({key: self.sample(key)})
        with closing(readonly(self.wallet)) as db:
            for table, rows in before.items():
                self.assertEqual(
                    rows, list(map(tuple, db.execute(f"SELECT * FROM {table}")))
                )
        with closing(readonly(self.worker.path)) as db:
            for table in (
                "attempts",
                "physical_forward",
                "entry_probes",
                "entry_blocks",
            ):
                self.assertEqual(
                    db.execute(f"select count(*) from {table}").fetchone()[0], 0
                )
            self.assertEqual(
                db.execute("select count(*) from weekly_veto_probes").fetchone()[0], 1
            )
        self.assertIsNone(self.worker.weekly_study.claim(self.start + 899))
        self.assertEqual(self.worker.weekly_study.claim(self.start + 900), key)
        self.assertIsNone(self.worker.calibration.claim(self.start + 901))
        self.assertIsNone(self.worker.forward.claim(self.start + 901))
        self.assertEqual(
            self.worker.calibration.policy(self.start + 2000)["proposals_24h"], 0
        )

    def test_independent_lots_and_cash_and_causal_committee_and_news(self):
        keys = [
            "gate:MIN_USDT",
            "gate:INPUT_USDT",
            "gate:NEWS_USDT",
            "gate:RISK_USDT",
            "gate:COMMITTEE_USDT",
        ]
        self.run_cycle({keys[0]: self.sample(keys[0], min_quote="999999")})
        s = self.sample(keys[1])
        s["bars"][-1] = (s["bars"][-1][0], 113, self.feed.now + 2)
        self.run_cycle({keys[1]: s})
        self.run_cycle({keys[2]: self.sample(keys[2])}, news_gate={"fresh": False})
        with self.engine._conn(True) as db:
            db.execute("UPDATE portfolio SET halted=1")
        self.run_cycle({keys[3]: self.sample(keys[3])})
        self.registry.committee_for_external.return_value = {"veto": True, "factor": 0}
        self.run_cycle({keys[4]: self.sample(keys[4])})
        r = report(self.worker.path, self.feed.now)
        self.assertEqual((r["compras_comparables"], r["candidatas_observadas"]), (0, 5))
        self.assertTrue(any("mínimo" in reason for reason in r["descartes"]))
        self.assertTrue(any("pausadas" in reason for reason in r["descartes"]))
        for reason in (
            "noticias_caducadas",
            "veto_comite",
            "procedencia_temporal_no_verificada",
        ):
            self.assertEqual(r["descartes"][reason], 1)

    def test_both_return_signs_missing_and_overlapping_cohort_and_shared_costs(self):
        keys = ["gate:DOGE_USDT", "gate:OTHER_USDT", "mexc:MISSING_USDT"]
        self.feed.now += 10
        self.run_cycle({k: self.sample(k) for k in keys})
        self.feed.now += 900 - 1
        with closing(sqlite3.connect(self.worker.path)) as db, db:
            early = self.sample(keys[0], 116)
            self.worker.weekly_study.observe(
                db, keys[0], early["audit_depth"], early["book"], self.feed.now
            )
            self.feed.now += 11
            for k, price in zip(keys, [119, 105], strict=False):
                s = self.sample(k, price)
                self.worker.weekly_study.observe(
                    db, k, s["audit_depth"], s["book"], self.feed.now
                )
        self.assertEqual(
            report(self.worker.path, self.feed.now - 12)["parejas_maduras"], 0
        )
        self.assertFalse(
            report(self.worker.path, self.feed.now)["cohortes"][0]["incluida"]
        )
        # A second formation starts inside the first's observation horizon.
        self.feed.now = self.start + HORIZON + 5
        next_key = "gate:NEXT_USDT"
        self.run_cycle({next_key: self.sample(next_key)})
        done = report(self.worker.path, self.start + 3 * HORIZON + 61)
        self.assertEqual(done["parejas_maduras"], 2)
        self.assertTrue(done["cohortes"][0]["incluida"])
        self.assertFalse(done["cohortes"][1]["sin_solapamiento"])
        self.assertEqual(done["descartes"]["libro_salida_ausente"], 2)
        result = {r["mercado"]: r for r in done["mercados"]}
        self.assertLess(result[keys[0]]["ventaja_veto_centimos"], 0)
        self.assertGreater(result[keys[1]]["ventaja_veto_centimos"], 0)
        self.assertEqual(result[keys[1]]["tramos_por_lado"], 2)

    def test_exit_exchange_minimum_cannot_be_ignored(self):
        self.run_cycle({self.market: self.sample(self.market)})
        self.feed.now += HORIZON
        s = self.sample(self.market, 110, min_quote="999999")
        with closing(sqlite3.connect(self.worker.path)) as db, db:
            self.worker.weekly_study.observe(
                db, self.market, s["audit_depth"], s["book"], self.feed.now
            )
        value = report(self.worker.path, self.feed.now)
        self.assertEqual(value["parejas_maduras"], 0)
        self.assertEqual(value["descartes"], {"minimo_salida": 1})

    def test_operator_dispatch_precedes_optional_study_failure(self):
        shadow = self.market
        ordinary = "gate:SELL_USDT"
        timeline = []
        live_screen = self.worker.screen

        def screen(key, *args, **kwargs):
            if key == ordinary:
                return {"side": "sell", "net": 1}, {
                    "side": "sell",
                    "status": "preseleccion",
                }
            return live_screen(key, *args, **kwargs)

        def live(key, *args, **kwargs):
            timeline.append(("orden", key))
            return {"status": "ejecutada"}

        def shadow_error(*args):
            timeline.append(("contraste", args[3]))
            raise sqlite3.OperationalError("fuente opcional ocupada")

        t = self.feed.now
        state = {
            "signal_cycle": "c",
            "signal_asof": stamp(t),
            "asof": stamp(t),
            "halted": False,
            "news_gate": {"fresh": True},
            "equity_chf": 10000,
            "cash_chf": 10000,
        }
        reports = {}
        with (
            patch.object(self.engine, "state", return_value=state),
            patch.object(self.worker, "screen", side_effect=screen),
            patch.object(self.worker, "prime", return_value=([], set(), None)) as prime,
            patch.object(self.worker, "opinion", return_value={}),
            patch.object(self.worker, "consider", side_effect=live),
            patch.object(self.worker.weekly_study, "assess", side_effect=shadow_error),
        ):
            self.worker.evaluate(
                {shadow: self.sample(shadow), ordinary: self.sample(ordinary)},
                reports,
                {},
            )
        self.assertEqual(timeline, [("orden", ordinary), ("contraste", shadow)])
        self.assertEqual(set(prime.call_args.args[1]), {ordinary})
        self.assertEqual(reports[ordinary]["status"], "ejecutada")
        with closing(readonly(self.worker.path)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM entry_probes").fetchone()[0], 0
            )

    def test_missing_source_is_not_counted_as_a_buy(self):
        missing = [(self.market, "faltan velas")]
        self.worker.weekly_study.missing(missing, self.start)
        self.worker.weekly_study.missing(missing, self.start + 2)
        out = report(self.worker.path, self.start + 4)
        self.assertEqual(out["candidatas_observadas"], 0)
        self.assertEqual(len(out["franjas_sin_datos_de_senal"]), 1)
        self.assertEqual(out["estado"], "pendiente")
