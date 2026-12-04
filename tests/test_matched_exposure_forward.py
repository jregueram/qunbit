import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from market_replay import matched_exposure_forward as study
from paper_trading.diversified_forward import DiversifiedForward
from tests.test_diversified_forward import book, rules


def prices(t):
    n = (t-study.FIRST) // study.WEEK
    return [100 * 1.006**n, 100., 100., 1.]


def weekly(end):
    times = list(range(end - study.WINDOW * study.WEEK, end, study.WEEK))
    data = {"weeks": times, "raw": {}, "sources": {}, "volumes": {}, "history": {}}
    for i, p in enumerate(study.PAIRS):
        closes = [prices(t)[i] for t in times]
        data["raw"][p] = [[t, v, v, v, v, v, 1e5, 1] for t, v in zip(times, closes)]
        if i < 3:
            data["history"][study.ASSETS[i]] = closes
        data["volumes"][p] = 1e5
        data["sources"][p] = f"https://api.kraken.com/0/public/OHLC?pair={p}&interval=10080"
    return data


class Physical:
    def propose_strategic(self, **unused):
        return None


class WeeklyPairedObserver(unittest.TestCase):
    def journal(self, *, expired=None, partial_terminal=False):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        now = [study.FIRST + 300]
        def books():
            return {p: book(v, now[0], .001 if partial_terminal and now[0] >= study.TERMINAL + study.WEEK else 100000)
                    for p, v in zip(study.PAIRS, prices(now[0]))}
        engine = DiversifiedForward(Path(root.name), Physical(), inputs=weekly, books=books,
                                    rules=rules, clock=lambda: now[0])
        for i in range(54):
            now[0] = study.FIRST + i * study.WEEK + 300
            if expired is not None and i == expired * 4 + 1:
                now[0] += study.SESSION + 1
            engine.step()
        return engine.path

    def final(self, path):
        with patch.object(study.time, "time", return_value=study.CUT):
            return study.report(path)

    def test_completed_and_expired_receipts_reconciled_without_qpu(self):
        path = self.journal(expired=2)
        result = self.final(path)
        self.assertIn(result["estado"], ("criterio_no_superado", "revisar_riesgo_y_costes"), result)
        self.assertEqual((result["planes_visibles"], result["ventanas_vencidas"],
                          result["revisiones_con_libros"]), (13, 1, 12))
        self.assertEqual(result["exceso_relativo_cierres"]["paired_weeks"], 52)
        self.assertEqual(D(result["exceso_liquidado_chf"]),
                         D(result["neto_exacto_chf"]) - D(result["neto_mezcla_chf"]))
        self.assertGreater(D(result["exceso_liquidado_chf"]), 0)

    def test_only_coverage_before_cut_and_preexisting_plan_excluded(self):
        path = self.journal()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO plans(week_end,known,inputs,problems,wallets) VALUES(?,?,'bad','bad','bad')",
                       (study.FIRST - study.CADENCE, study.REGISTERED - 5))
            db.execute("UPDATE plans SET execution='broken'")
        at = study.FIRST + study.WEEK + 900
        with patch.object(study.time, "time", return_value=at):
            result = study.report(path)
            self.assertEqual((result["estado"], result["planes_visibles"], result["ventanas_ejecutadas"]),
                             ("observacion", 1, 1))
            self.assertNotIn("neto_exacto_chf", result)
            with self.assertRaisesRegex(ValueError, "consulta_futura"):
                study.report(path, as_of=study.CUT)
        self.assertEqual(self.final(path)["estado"], "evidencia_insuficiente")

    def test_missing_plan_or_liquidation_window_never_counts_as_cash(self):
        path = self.journal(expired=13)
        self.assertEqual(self.final(path)["motivo"], "liquidacion_sin_libros")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM plans WHERE week_end=?", (study.FIRST,))
        self.assertEqual(self.final(path)["motivo"], "plan_ausente")

    def test_observed_future_volume_and_tampered_receipt_are_rejected(self):
        path = self.journal()
        with closing(sqlite3.connect(path)) as db, db:
            first = db.execute("SELECT executed,execution FROM plans WHERE week_end=?", (study.FIRST,)).fetchone()
            db.execute("UPDATE weekly_marks SET observed=? WHERE week_end=?", (first[0]+1, study.FIRST+study.WEEK))
        self.assertEqual(self.final(path)["motivo"], "volumen_conocido_despues_de_ejecutar")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE weekly_marks SET observed=? WHERE week_end=?", (first[0], study.FIRST+study.WEEK))
            body = json.loads(first[1])
            body["cash_chf"]["classical_exact"] = "-1"
            db.execute("UPDATE plans SET execution=? WHERE week_end=?", (json.dumps(body), study.FIRST))
        self.assertEqual(self.final(path)["motivo"], "ejecucion_exacta_no_reconciliada")

    def test_terminal_residual_omits_primary_pnl(self):
        result = self.final(self.journal(partial_terminal=True))
        self.assertEqual(result["estado"], "liquidacion_parcial")
        self.assertIsNone(result["resultado_neto"])
        self.assertGreater(D(result["unidades_restantes"]["exacta"]["BTC"]), 0)

    def test_terminal_book_future_tick_and_mark_recorded_after_final_cutoff(self):
        path = self.journal()
        with closing(sqlite3.connect(path)) as db, db:
            stamp, raw = db.execute("SELECT executed,execution FROM plans WHERE week_end=?", (study.TERMINAL,)).fetchone()
            body = json.loads(raw)
            body["books"]["USDCHF"]["ask_at"] = stamp + .01
            db.execute("UPDATE plans SET execution=? WHERE week_end=?", (json.dumps(body), study.TERMINAL))
        self.assertEqual(self.final(path)["motivo"], "libros_fuera_de_ventana")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE plans SET execution=? WHERE week_end=?", (raw, study.TERMINAL))
            db.execute("UPDATE weekly_marks SET observed=? WHERE week_end=?", (study.CUT+1, study.TERMINAL+study.WEEK))
        self.assertEqual(self.final(path)["motivo"], "marca_ausente")
