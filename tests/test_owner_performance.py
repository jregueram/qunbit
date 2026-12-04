import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend.owner_performance import (
    FILE,
    MAX_AGE,
    PAIR_AGE,
    PrivatePerformance,
    aggregate_liquidity,
    build,
    publish,
)
from paper_trading.v2_stream import PUBLIC_SOURCES
from scripts.frozen_portfolio import NAME


class OwnerPerformance(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        (self.root / "morning-monitor").mkdir()
        self.now = 1800000000
        self.first = {
            "at": self.now,
            "cycle_at": self.now,
            "owner": "owner-id",
            "capital": 1000100,
            "equity": 1000000,
            "core": 0,
            "extended": 0,
            "core_n": 0,
            "extended_n": 0,
            "core_fees": 0,
            "extended_fees": 0,
            "stale": 0,
            "missing": 0,
        }
        self.last = {
            **self.first,
            "at": self.now + 60,
            "cycle_at": self.now + 59,
            "capital": 1000600,
            "equity": 1000600,
            "core": 1,
            "core_n": 1,
            "core_fees": 10,
        }
        with closing(sqlite3.connect(self.root / "paper_v2.sqlite3")) as db, db:
            db.executescript(
                "CREATE TABLE fills(id,cycle,asset,gross,fee);"
                "CREATE TABLE cycles(id,source);CREATE TABLE market_fills(receipt,gross,fee);"
            )
            db.execute("INSERT INTO cycles VALUES(1,?)", (next(iter(PUBLIC_SOURCES)),))
            db.execute("INSERT INTO fills VALUES(1,1,'BTC',10000,10)")
            db.execute(
                "INSERT INTO market_fills VALUES(?,10000,10)",
                (json.dumps({"source": "unknown"}),),
            )
        directory = self.root / "comparacion-inventario"
        directory.mkdir()
        with closing(sqlite3.connect(directory / "observacion.sqlite3")) as db, db:
            db.executescript(
                "CREATE TABLE baseline(id,body);CREATE TABLE samples(at,complete,body);"
                "CREATE TABLE archive(at,complete,body);"
            )
            db.execute(
                "INSERT INTO baseline VALUES(1,?)",
                (json.dumps({"revision": self.first}),),
            )
            for table, offset, covered, net in (
                ("archive", 15, 18, 40),
                ("samples", 55, 17, 999),
                ("samples", 61, 18, 9999),
            ):
                summary = {
                    "activos_valorados": covered,
                    "activos_necesarios": 18,
                    "resultado": {
                        "pl_real_paper_centimos": net,
                        "pl_inventario_fijo_centimos": 20,
                        "pl_efectivo_centimos": 0,
                        "diferencia_real_menos_conservar_centimos": net - 20,
                    },
                }
                db.execute(
                    "INSERT INTO " + table + " VALUES(?,?,?)",
                    (self.now + offset, int(covered == 18), json.dumps(summary)),
                )

    def args(self, **end):
        return (
            self.root,
            [(0, self.first), (1, {**self.last, **end})],
            [(NAME, json.dumps(self.first))],
            None,
        )

    def test_booked_costs_replaced_once_and_contributions_removed(self):
        report = build(*self.args())
        self.assertEqual(report["interval"]["owner_pnl_cents"], 100)
        self.assertEqual(report["interval"]["cash_pnl_cents"], 0)
        self.assertEqual(report["interval"]["inherited_pnl_cents"], -100)
        self.assertEqual(report["interval"]["contributions_cents"], 500)
        self.assertEqual(
            report["fees"],
            {
                "total": 1,
                "covered": 1,
                "reconstructed": 1,
                "booked_cents": 10,
                "scenario_fee_cents": 80,
                "scenario_pnl_cents": 30,
            },
        )
        for end in (
            {"extended": 1, "extended_n": 1, "extended_fees": 10},
            {"core_fees": 11},
        ):
            self.assertIsNone(build(*self.args(**end))["fees"]["scenario_pnl_cents"])

    def test_incomplete_now_uses_separately_dated_full_pair_and_ignores_future(self):
        pair = build(*self.args())["pair"]
        self.assertFalse(pair["latest"]["full"])
        self.assertEqual(pair["latest"]["asof_epoch"], self.now + 55)
        self.assertEqual(pair["latest"]["covered"], 17)
        self.assertNotIn("owner_cents", pair["latest"])
        self.assertEqual(pair["complete"]["asof_epoch"], self.now + 15)
        self.assertEqual(pair["complete"]["owner_cents"], 40)
        self.assertEqual(pair["complete"]["excess_cents"], 20)
        self.first["owner"] = "different"
        self.assertIsNone(build(*self.args())["pair"]["complete"])

    def test_absence_staleness_and_cached_publication_never_replay_ledger(self):
        now = [self.now + 60]
        reader = PrivatePerformance(self.root, lambda: now[0])
        self.assertEqual(reader.get(), {"status": "missing"})
        publish(*self.args())
        path = self.root / "morning-monitor" / FILE
        with patch(
            "backend.owner_performance.readonly",
            side_effect=AssertionError("HTTP read ledger"),
        ):
            self.assertEqual(reader.get()["status"], "available")
            with patch.object(
                Path, "open", side_effect=AssertionError("repeated JSON read")
            ):
                now[0] += MAX_AGE + PAIR_AGE + 1
                self.assertEqual(reader.get()["status"], "stale")
                self.assertTrue(reader.get()["pair_stale"])
                now[0] = self.now
                self.assertEqual(reader.get(), {"status": "unavailable"})
            path.write_bytes(b"bad")
            self.assertEqual(reader.get(), {"status": "unavailable"})
            path.unlink()
            self.assertEqual(reader.get(), {"status": "missing"})

    def test_missing_and_old_valuations(self):
        report = build(*self.args(missing=1))
        self.assertEqual(report["interval"]["source_state"], "missing")
        self.assertIsNone(report["interval"]["owner_pnl_cents"])
        self.assertIsNone(report["fees"]["scenario_pnl_cents"])
        report = build(*self.args(stale=1))
        self.assertEqual(report["interval"]["source_state"], "stale")
        self.assertEqual(report["interval"]["fresh_samples"], 1)

    def test_only_aggregate_depth_is_published_and_old_rows_have_no_depth(self):
        self.assertIsNone(build(*self.args())["pair"]["liquidity"])
        private = {
            "limitaciones": {"secret-market": "private"},
            "patas": {"secret-market": {"bid": "50"}},
            "depositos": 3,
            "depositos_con_libros": 3,
            "patas_insuficientes": 2,
            "cobertura_conjunta_en_punta": False,
            "completa_con_costes_y_lotes": False,
            "neto_paper_chf_centimos": 999,
        }
        with (
            closing(
                sqlite3.connect(
                    self.root / "comparacion-inventario" / "observacion.sqlite3"
                )
            ) as db,
            db,
        ):
            row = db.execute(
                "SELECT body FROM samples WHERE at=?", (self.now + 55,)
            ).fetchone()
            payload = json.loads(row[0])
            payload["liquidacion_en_punta"] = {
                "operada": private,
                "conservada": {
                    **private,
                    "patas_insuficientes": 0,
                    "cobertura_conjunta_en_punta": True,
                    "completa_con_costes_y_lotes": True,
                    "neto_paper_chf_centimos": 9876,
                },
            }
            db.execute(
                "UPDATE samples SET body=? WHERE at=?",
                (json.dumps(payload), self.now + 55),
            )
        public = build(*self.args())["pair"]["liquidity"]
        self.assertNotIn("secret-market", json.dumps(public))
        self.assertEqual(public["asof_epoch"], self.now + 55)
        self.assertEqual(
            public["owner"],
            {"volume": "insufficient", "short_legs": 2, "net_cash_cents": None},
        )
        self.assertEqual(public["frozen"]["net_cash_cents"], 9876)

    def test_owner_net_needs_evidence_of_remaining_paper_depth(self):
        complete = dict(patas_insuficientes=0, cobertura_conjunta_en_punta=True,
                        completa_con_costes_y_lotes=True, neto_paper_chf_centimos=1250)
        for additions, expected in (({}, None), ({"patas_no_cubiertas_tras_diario": False}, None),
                                   ({"patas_no_cubiertas_tras_diario": 1}, None),
                                   ({"patas_no_cubiertas_tras_diario": 0}, 1250)):
            aggregate = aggregate_liquidity({"operada": {**complete, **additions}, "conservada": complete}, self.now)
            self.assertEqual(aggregate["owner"]["net_cash_cents"], expected)
            self.assertEqual(aggregate["frozen"]["net_cash_cents"], 1250)
