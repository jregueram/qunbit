import json
import sqlite3
import unittest
from contextlib import closing
from decimal import Decimal as D
from unittest.mock import patch

from market_replay.qpu_contribution import run
from market_replay.qpu_review import END, FROZEN_POLICY, FROZEN_SOURCE
from paper_trading.market_orders import converted
from paper_trading.qpu_forward import ForwardStudy, depth
from paper_trading.v2_market import Book, stamp
from tests import test_physical_verdicts as fixtures


class PhysicalContribution(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PhysicalHistory()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.dir
        self.key = self.fixture.market
        self.start = self.fixture.base + 75
        self.close = (self.start // 300 + 1) * 300
        self.wall_clock = self.enterContext(patch("time.time", return_value=self.close + 86400))
        self.wallet = self.root / "paper_v2.sqlite3"
        self.market = self.root / "universe-strategy.sqlite3"
        self.fixture.job("first", self.fixture.base + 20, [self.key])
        self.fixture.effect("first", self.start, quantity_before_qpu="10")
        with closing(sqlite3.connect(self.wallet)) as db, db:
            db.executescript("""
              CREATE TABLE market_fills(at REAL,market_key TEXT,side TEXT,receipt TEXT);
              CREATE TABLE market_mark_history(wallet_asset TEXT,recorded_at REAL,source TEXT,native_book TEXT,fx_book TEXT);
              CREATE TABLE fills(asset TEXT,side TEXT,units INTEGER,cycle INTEGER,at REAL);
              CREATE TABLE cycles(id INTEGER,books TEXT);
            """)
        with closing(sqlite3.connect(self.market)) as db, db:
            db.execute(
                "CREATE TABLE bars(market TEXT,close_at REAL,close_price REAL,known REAL)"
            )
            db.executemany(
                "INSERT INTO bars VALUES(?,?,?,?)",
                [
                    (self.key, self.close, 10, self.close + 2),
                    (self.key, self.close + 300, 11, self.close + 303),
                ],
            )

    def book(self, at, bid, ask, depth="100"):
        return Book(D(bid), D(ask), D(depth), D(depth), at, at, at).record()

    def mark(self, at, bid, ask, depth="100", received=None):
        known = at if received is None else received
        book = self.book(known, bid, ask, depth)
        with closing(sqlite3.connect(self.wallet)) as db, db:
            db.execute(
                "INSERT INTO market_mark_history VALUES(?,?,?,?,?)",
                (
                    "@" + self.key,
                    at,
                    "gate · STONK_USDT × Kraken USDTCHF",
                    json.dumps(book),
                    json.dumps(self.book(known, "1", "1", "1000")),
                ),
            )

    def test_paired_cash_and_two_distinct_real_books_use_costs_and_next_close(self):
        self.mark(self.start, "1", "1")  # already known at decision
        self.mark(self.start + 1, "10", "10.01")
        self.mark(self.start + 2, "9", "9")  # more favorable but not first
        self.mark(self.close + 3, "10.2", "11")
        result = run(self.root, self.close + 303)
        money = result["comparacion_chf"]
        self.assertEqual(money["pares_con_dos_libros"], 1)
        # 10 * ask * 1.0005 rounds up to 100.16, fee .11.
        # 10 * bid * .9995 rounds down to 101.94, fee .11.
        self.assertEqual(money["presupuesto_inicial_medio_comun_chf"], 100.27)
        self.assertEqual(money["resultado_medio_solo_comite_chf"], 1.56)
        self.assertEqual(money["resultado_medio_con_qpu_chf"], 0)
        self.assertEqual(money["diferencia_media_qpu_menos_comite_chf"], -1.56)
        self.assertEqual(money["comision_media_solo_comite_chf"], 0.22)
        self.assertEqual(money["demora_media_entrada_segundos"], 1)
        self.assertEqual(money["demora_media_salida_segundos"], 3)
        self.assertEqual(
            result["contexto_cierres_nativos"]["cambio_bruto_medio_solo_comite_pct"], 10
        )
        self.assertEqual(
            result["contexto_cierres_nativos"]["cambio_bruto_medio_con_qpu_pct"], 0
        )
        self.assertEqual(result, run(self.root, self.close + 303))

    def forward_fixture(self, side="buy", baseline="10", after=None, *,
                        certified=False, exit_bid="10.2", exit_fx_depth="1000"):
        self.now = self.start
        self.calls = []

        def quote(key):
            self.calls.append((key, self.now))
            bid, ask = ("10", "10.01") if self.now < self.close else (exit_bid, "11")
            native = self.book(self.now, bid, ask)
            fx = self.book(self.now, "1", "1", "1000" if self.now < self.close else exit_fx_depth)
            meta = {
                "market_key": key,
                "source": "gate · STONK_USDT × Kraken USDTCHF",
                "quote": "USDT",
                "native_depth": native,
                "fx_depth": fx,
            }
            if certified:
                # Gate stress scenario of 1% (100 bp), plus the CHF conversion.
                rules = dict(quantity_step="0.000001", min_quantity="0.000001",
                             min_quote="0.01", catalog_observed_at=self.now - 1)
                meta.update(rules, venue="gate", base="STONK", catalog_fee_bps=100,
                            fx_rules={**rules, "quantity_step": "0.001"})
            return meta, converted(depth(native), depth(fx))

        study = ForwardStudy(self.market, lambda: self.now, quote)
        meta, book = quote(self.key)
        self.calls.clear()
        with closing(sqlite3.connect(self.market)) as db, db:
            facts = json.loads(
                db.execute("SELECT payload FROM physical_decisions LIMIT 1").fetchone()[
                    0
                ]
            )
            facts.update(
                side=side,
                quantity_without_qpu=baseline,
                quantity_after_qpu=after,
                outcome="qpu_objetivo_cero" if after is None else "ejecutada",
            )
            if certified:
                facts["baseline_sizing_version"] = 2
                facts["input_hash"] = "test-" + self.key
            sample = {"audit_depth": meta, "book": book}
            study.record(db, facts, sample, self.now)
            study.record(db, facts, sample, self.now + 1)
            self.assertEqual(
                db.execute("SELECT count(*) FROM physical_forward").fetchone()[0], 1
            )
        return study

    def test_reports_keep_frozen_pair_blind_until_actual_and_requested_cutoffs(self):
        study = self.forward_fixture(certified=True)
        with closing(sqlite3.connect(self.market)) as db, db:
            facts = json.loads(db.execute("SELECT facts FROM physical_forward").fetchone()[0])
            facts.update(study_source_hash=FROZEN_SOURCE, study_policy=FROZEN_POLICY)
            db.execute("UPDATE physical_forward SET facts=?", (json.dumps(facts),))
        self.now += 2
        study.poll()
        self.now = self.close
        study.poll()

        for requested, clock in ((self.close + 60, END + 1), (END + 1, self.close + 60)):
            self.wall_clock.return_value = clock
            summary = run(self.root, requested)
            self.assertEqual(summary["corte_utc"], stamp(min(requested, clock)))
            formal = summary["revision_prerregistrada_por_plaza"]
            self.assertEqual((formal["estado"], formal["pares"]), ("observacion", 1))
            overview = summary["estudio_prospectivo"]
            self.assertEqual(overview["por_lado"], {})
            self.assertEqual(overview["costes_por_plaza"]["por_lado"], {})
            self.assertEqual(overview["cobertura"]["pares_por_plaza_reservados"], 1)
            from scripts.morning_paper import comparisons
            morning = comparisons(self.root, self.start, requested)
            self.assertIn("1 con costes por plaza y 1 con costes del motor", morning)
            self.assertNotIn("el P/L medio por caso", morning)

        self.wall_clock.return_value = END + 1
        final = run(self.root, END)
        self.assertEqual(final["revision_prerregistrada_por_plaza"]["estado"], "muestra_insuficiente")
        self.assertEqual(final["estudio_prospectivo"]["costes_por_plaza"]["por_lado"]["buy"]["pares"], 1)

    def test_commission_and_fx_lots_can_reverse_the_net_result(self):
        study = self.forward_fixture(certified=True)
        self.now += 2
        study.poll()
        self.now = self.close
        study.poll()
        final = run(self.root, self.close + 60)["estudio_prospectivo"]
        row = final["costes_por_plaza"]["por_lado"]["buy"]
        # Native + FX buy rounds to 100.151 USDT, or 100.21 CHF gross.
        # 101.949 USDT on sale -> 101.89 CHF. Fees in cents: 101+21 and 102+21.
        self.assertEqual(row["presupuesto_medio_chf"], 101.43)
        self.assertEqual(row["comision_media_comite_chf"], 2.45)
        self.assertEqual(row["comite_medio_chf"], -0.77)
        self.assertEqual(row["diferencia_media_chf"], 0.77)
        self.assertEqual(final["por_lado"]["buy"]["comite_medio_chf"], 1.24)

    def test_legacy_record_does_not_acquire_independent_sizes_or_venue_fees(self):
        study = self.forward_fixture()
        self.now += 2
        study.poll()
        self.now = self.close
        study.poll()
        result = run(self.root, self.close + 60)["estudio_prospectivo"]["costes_por_plaza"]
        self.assertEqual(result["por_lado"], {})
        self.assertEqual(result["exclusiones"], {"version_sin_dimensionamiento_independiente": 1})

    def test_exact_sale_of_fx_lot_can_fit_when_continuous_model_rejects_it(self):
        study = self.forward_fixture(certified=True, exit_bid="10.20004", exit_fx_depth="101.949")
        self.now += 2
        study.poll()
        self.now = self.close
        study.poll()
        result = run(self.root, self.close + 60)["estudio_prospectivo"]
        self.assertEqual(result["sin_valoracion"], {"profundidad_insuficiente": 1})
        self.assertEqual(result["costes_por_plaza"]["por_lado"]["buy"]["pares"], 1)

    def test_hash_for_another_candle_window_excludes_both_sizing_arms(self):
        study = self.forward_fixture(certified=True)
        self.now += 2
        study.poll()
        self.now = self.close
        study.poll()
        with closing(sqlite3.connect(self.market)) as db, db:
            db.execute("UPDATE physical_forward SET facts=json_set(facts,'$.input_hash','wrong-window')")
        result = run(self.root, self.close + 60)["estudio_prospectivo"]
        self.assertEqual(result["sin_valoracion"], {"dictamen_sin_correspondencia": 1})
        self.assertEqual(result["costes_por_plaza"]["por_lado"], {})

    def test_future_exit_catalog_and_rounded_up_entry_depth_reject_only_venue_scenario(self):
        study = self.forward_fixture(certified=True)
        self.now += 2
        study.poll()
        self.now = self.close
        study.poll()
        with closing(sqlite3.connect(self.market)) as db, db:
            db.execute("UPDATE physical_forward SET exit_book=json_set(exit_book, '$.lot_rules.catalog_observed_at', exit_at+1)")
        result = run(self.root, self.close + 60)["estudio_prospectivo"]
        self.assertEqual(result["costes_por_plaza"]["exclusiones"], {"lotes_sin_evidencia_vigente": 1})
        with closing(sqlite3.connect(self.market)) as db, db:
            db.execute("UPDATE physical_forward SET exit_book=json_set(exit_book, '$.lot_rules.catalog_observed_at', exit_at-1)")
            # FX requirement before rounding 100.15005, after lot rounding 100.151.
            raw = json.loads(db.execute("SELECT entry_book FROM physical_forward").fetchone()[0])
            raw["fx_book"]["ask_size"] = "100.1501"
            raw["book"] = converted(depth(raw["native_book"]), depth(raw["fx_book"])).record()
            db.execute("UPDATE physical_forward SET entry_book=?", (json.dumps(raw),))
        result = run(self.root, self.close + 60)["estudio_prospectivo"]
        self.assertEqual(result["por_lado"]["buy"]["pares"], 1)
        self.assertEqual(result["costes_por_plaza"]["exclusiones"], {"profundidad_insuficiente_tras_redondeo": 1})

    def test_prospective_records_bid_ask_native_fx_and_two_cost_legs_then_restarts(
        self,
    ):
        study = self.forward_fixture()
        study.poll()
        self.assertEqual(self.calls, [])
        self.now += 2
        study.poll()
        restarted = ForwardStudy(self.market, study.clock, study.quote)
        self.now = self.close
        restarted.poll()
        restarted.poll()
        self.assertEqual(len(self.calls), 2)
        early = run(self.root, self.close + 59)["estudio_prospectivo"]
        self.assertEqual(early["cobertura"]["horizontes_pendientes"], 1)
        final = run(self.root, self.close + 60)["estudio_prospectivo"]
        row = final["por_lado"]["buy"]
        self.assertEqual(
            (row["pares"], row["de_dos_tramos"], row["comision_media_comite_chf"]),
            (1, 1, 0.44),
        )
        # 100.21 + .22 CHF at entry; 101.89 - .22 at exit.
        self.assertEqual(
            (
                row["presupuesto_medio_chf"],
                row["comite_medio_chf"],
                row["qpu_medio_chf"],
            ),
            (100.43, 1.24, 0),
        )
        self.assertEqual(row["diferencia_media_chf"], -1.24)
        with closing(sqlite3.connect(self.market)) as db:
            start = json.loads(
                db.execute("SELECT decision_book FROM physical_forward").fetchone()[0]
            )
            self.assertEqual(start["native_book"]["ask"], "10.01")
            self.assertEqual(start["fx_book"]["bid_at"], self.start)

    def test_prospective_sell_uses_independent_inventory_and_liquidation_bid(self):
        study = self.forward_fixture("sell", "0", "10")
        self.now = self.start + 1
        study.poll()
        self.now = self.close + 2
        study.poll()
        row = run(self.root, self.close + 60)["estudio_prospectivo"]["por_lado"]["sell"]
        # Physical exits all now, committee holds all until the fixed horizon.
        self.assertGreater(row["comite_medio_chf"], 0)
        self.assertEqual(row["qpu_medio_chf"], 0)
        self.assertEqual(row["efectivo_medio_chf"], 0)
        self.assertEqual(row["diferencia_media_chf"], -row["comite_medio_chf"])

    def test_prospective_budget_survives_restart_and_abandons_expired_book(self):
        study = self.forward_fixture()

        def fail(key):
            self.calls.append(key)
            raise OSError("Temporal")

        study.quote = fail
        for offset in (1, 2, 6, 7, 12):
            self.now = self.start + offset
            try:
                study.poll()
            except OSError:
                pass
        self.assertEqual(len(self.calls), 2)
        restarted = ForwardStudy(self.market, study.clock, fail)
        self.now = self.close + 61
        restarted.poll()
        self.assertEqual(len(self.calls), 2)
        out = run(self.root, self.close + 61)["estudio_prospectivo"]
        self.assertEqual(out["sin_valoracion"], {"libro_entry_ausente": 1})
        self.assertFalse(out["por_lado"])

    def test_first_book_with_insufficient_depth_and_common_fx_consumption(self):
        self.mark(self.start + 1, "10", "10.01")
        self.mark(self.start + 2, "10", "10.01")
        self.mark(self.close + 3, "10.2", "11")
        # Different product using the same displayed FX ask. Its booked
        # 950 USDT uses most of the displayed 1,000 USDT ask size.
        at = self.start - 80
        fill = {
            "side": "buy",
            "quantity": "95",
            "source": "gate · OTHER_USDT × Kraken USDTCHF",
            "native_book": self.book(at, "10", "10"),
            "fx_book": self.book(at, "1", "1", "1000"),
        }
        with closing(sqlite3.connect(self.wallet)) as db, db:
            db.execute(
                "INSERT INTO market_fills VALUES(?,?,?,?)",
                (at, "gate:OTHER_USDT", "buy", json.dumps(fill)),
            )
        result = run(self.root, self.close + 400)
        self.assertEqual(
            result["pares_sin_valoracion"], {"profundidad_insuficiente_para_ambos": 1}
        )
        self.assertIsNone(result["comparacion_chf"]["resultado_medio_con_qpu_chf"])
        self.assertEqual(
            result["contexto_cierres_nativos"]["pares_de_cierres_posteriores"], 1
        )

    def test_unmatured_stale_and_future_quotes_never_enter(self):
        self.mark(self.start + 1, "9", "9", received=self.start - 1)
        self.mark(self.close + 61, "10", "10")
        early = run(self.root, self.close + 59)
        self.assertEqual(
            early["pares_sin_valoracion"], {"ventana_salida_sin_madurar": 1}
        )
        self.assertEqual(
            early["contexto_cierres_nativos"]["pares_de_cierres_posteriores"], 0
        )
        late = run(self.root, self.close + 303)
        self.assertEqual(late["pares_sin_valoracion"], {"faltan_ambos_libros_chf": 1})
        self.assertIsNone(
            late["comparacion_chf"]["diferencia_media_qpu_menos_comite_chf"]
        )
        self.assertEqual(
            late["contexto_cierres_nativos"][
                "diferencia_media_qpu_menos_comite_puntos_pct"
            ],
            -10,
        )

    def test_duplicate_jobs_wrong_source_and_upserted_payload_are_excluded(self):
        base = self.fixture.base
        self.fixture.job("second", base + 20, [self.key])
        self.fixture.effect("second", self.start + 2, quantity_before_qpu="8")
        self.fixture.effect("first", self.start, known_at=stamp(base + 21))
        with closing(sqlite3.connect(self.market)) as db, db:
            db.execute(
                "UPDATE physical_decisions SET last_at=? WHERE job='second'",
                (self.close + 500,),
            )
            db.execute(
                "INSERT INTO physical_decisions VALUES(?,?,?,?,?,?,?)",
                ("x", self.key, "buy", "x", self.start, self.start, "bad"),
            )
        out = run(self.root, self.close + 400)
        self.assertEqual(out["cobertura"]["comparaciones_de_tamano_pareadas"], 1)
        self.assertEqual(out["cobertura"]["registros_de_reanalisis"], 3)
        self.assertEqual(
            out["exclusiones_de_cohorte"]["recibo_sin_trazabilidad_temporal"], 1
        )
        self.assertEqual(
            out["exclusiones_de_cohorte"][
                "sin_medicion_aceptada_coincidente_y_vigente"
            ],
            1,
        )
