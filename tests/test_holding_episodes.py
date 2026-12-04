import json
import sqlite3
import unittest
from copy import deepcopy

from market_replay.holding_episodes import entry_rule, episodes, metadata
from paper_trading.v2_market import SCALE, stamp


def book(mid, at):
    return dict(bid=mid, ask=mid, bid_at=at, ask_at=at, received_at=at)


def receipt(seq, at, side, quantity, gross, mid, origin="ampliados"):
    return dict(origen=origin, secuencia=seq, saldo="X", hora=at, lado=side,
                unidades_minimas=quantity*SCALE, bruto_centimos=gross,
                comision_centimos=5, libro_chf=book(mid, at))


def snapshot(fills, units, mark, net, cost, deposits=()):
    return {
        "corte_utc": stamp(60), "ciclo": 8, "recibos_normalizados": fills,
        "aportaciones": deposits, "resumen": {"resultado_neto_centimos": net},
        "saldos": {"X": dict(unidades_minimas=units*SCALE, valor_centimos=mark, marca_vigente=False,
                             recibos=len(fills), comisiones_centimos=5*len(fills),
                             resultado_neto_centimos=net, coste_ejecucion_cubierto_centimos=cost)},
    }


class HoldingEpisodes(unittest.TestCase):
    def test_partial_sales_then_new_position_match_cash_to_cent(self):
        buysell = [receipt(1, 10, "buy", 2, 2000, 10), receipt(2, 20, "sell", 1, 1190, 12),
                   receipt(3, 25, "sell", 1, 1180, 12), receipt(4, 30, "buy", 1, 1500, 15)]
        snap = snapshot(buysell, 1, 1600, 450, 30)
        evidence = {("ampliados", i): ("automatic", "x:1", "momentum/5") for i in range(1, 5)}
        report = episodes(snap, evidence)
        first, second = report["episodios"]
        self.assertEqual(report["total"]["compras_con_regla"], 2)
        self.assertEqual(report["total"]["con_perdida_antes_de_comision"], 0)
        self.assertEqual(first["evidencia_compras"][0]["recibo"], "ampliados/1")
        self.assertEqual((first["segundos"], first["ventas"], first["estado"]), (15, 2, "cerrado"))
        self.assertEqual(first["resultado_neto_centimos"], 355)
        self.assertEqual(first["movimiento_mercado_centimos"], 400)
        self.assertEqual(first["regla_entradas"], "momentum/5")
        self.assertEqual((second["segundos"], second["resultado_neto_centimos"], second["marca_vigente"]), (30, 95, False))
        snap["saldos"]["X"].update(valor_centimos=None, resultado_neto_centimos=None)
        snap["resumen"]["resultado_neto_centimos"] = None
        out = episodes(snap)
        self.assertEqual(out["total"]["resultado_conocido_centimos"], 355)
        self.assertIsNone(out["total"]["resultado_neto_centimos"])
        self.assertEqual(out["episodios"][1]["regla_entradas"], "regla_sin_acreditar")

    def test_in_kind_and_mixed_route_and_manual_entries(self):
        deposits = [dict(asset="X", units=SCALE, value_cents=500, at=stamp(10))]
        snap = snapshot([receipt(1, 20, "buy", 1, 600, 6), receipt(2, 30, "sell", 2, 1200, 6)],
                        0, 0, 90, 0, deposits)
        data = {("ampliados", 1): ("manual", "a", None), ("ampliados", 2): ("automatic", "b", None)}
        out = episodes(snap, data)
        row = out["episodios"][0]
        self.assertEqual(row["resultado_neto_centimos"], 90)
        self.assertEqual(row["regla_entradas"], "entradas_mixtas")
        self.assertEqual(row["rutas"], ["a", "aportación", "b"])
        self.assertEqual(row["referencias"], ["aporte/1", "ampliados/1", "ampliados/2"])
        self.assertEqual(row["origenes_entradas"], ["aportación", "manual"])
        only_deposit = snapshot([], 1, 570, 70, 0, deposits)
        self.assertEqual(episodes(only_deposit)["episodios"][0]["regla_entradas"], "aportación_en_especie")
        manual = snapshot([receipt(1, 20, "buy", 1, 600, 6)], 1, 600, -5, 0)
        self.assertEqual(episodes(manual, data)["episodios"][0]["regla_entradas"], "manual")

    def test_unknown_middle_missing_or_different_entry_rules_and_conflicting_receipts(self):
        fills = [receipt(1, 10, "buy", 1, 1000, 10), receipt(2, 11, "buy", 1, 1000, 10)]
        fills[0]["libro_chf"]["received_at"] = 10.1
        snap = snapshot(fills, 2, 2100, 90, 0)
        evidence = {("ampliados", 1): ("automatic", "a", "momentum/5"),
                    ("ampliados", 2): ("automatic", "a", None)}
        row = episodes(snap, evidence)["episodios"][0]
        self.assertEqual(row["sin_medio"], ["ampliados/1"])
        self.assertIsNone(row["movimiento_mercado_centimos"])
        self.assertEqual(row["regla_entradas"], "regla_sin_acreditar")
        evidence["ampliados", 2] = ("automatic", "a", "momentum/3")
        self.assertEqual(episodes(snap, evidence)["episodios"][0]["regla_entradas"], "varias_reglas")
        snap["saldos"]["X"]["resultado_neto_centimos"] = 91
        with self.assertRaisesRegex(ValueError, "no concilian"):
            episodes(snap)
        fills[1]["secuencia"] = 1
        with self.assertRaisesRegex(ValueError, "duplicado"):
            episodes(snap)

    def test_sales_cannot_borrow_a_later_or_simultaneous_cross_journal_deposit(self):
        for at, message in [(30, "precede"), (20, "simultáneos")]:
            with self.subTest(at=at), self.assertRaisesRegex(ValueError, message):
                episodes(snapshot([receipt(1, 20, "sell", 1, 605, 6)], 0, 0, 100, -5,
                                  [dict(asset="X", units=SCALE, value_cents=500, at=at)]))

    def test_decision_identity_and_closed_data_must_precede_fill(self):
        f = receipt(1, 3005, "buy", 1, 1000, 10)
        times = list(range(1500, 3000, 300))
        signal = dict(rule="momentum", window=13, quote_currency="USD",
                      last_closes=[dict(close_at=t, known_at=t+1, price=8) for t in times],
                      native_book=book(10, 3000))
        row = dict(origin="automatic", side="buy", decision_at=3002, decision_asset="gate:X",
                   market="gate:X", decision_side="buy", expires=3007, quote="USD", evidence=json.dumps(signal))
        self.assertEqual(entry_rule(f, row), "momentum/13")
        for field, altered in (("expires", 3005), ("decision_at", 3006), ("quote", "EUR"), ("decision_asset", "M:Y")):
            self.assertIsNone(entry_rule(f, row | {field:altered}))
        late = deepcopy(signal)
        late["last_closes"][-1]["known_at"] = 3003
        self.assertIsNone(entry_rule(f, row | {"evidence": json.dumps(late)}))
        f["origen"] = "núcleo"
        decision = json.dumps(dict(asset="X", side="buy", rule="momentum", window=5))
        history = dict(first_close_at=1400, last_close_at=2600, latest_received_at=2601, bars=5)
        core = dict(origin="automatic", side="buy", decision_at=3005, evidence=decision, history=json.dumps(history))
        self.assertEqual(entry_rule(f, core), "momentum/5")
        self.assertIsNone(entry_rule(f, core | {"history": json.dumps(history | {"bars": 3})}))

    def test_snapshot_enrichment_rejects_replaced_receipt(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE fills(id,asset,side,at,units,gross,fee,cycle);
            CREATE TABLE cycles(id,books);
            CREATE TABLE scans(cycle,at,report);
            CREATE TABLE market_fills(market_key,wallet_asset,origin,side,at,units,gross,fee,receipt);
        """)
        fill = receipt(1, 30, "buy", 1, 1000, 10)
        snap = snapshot([fill], 1, 1000, -5, 0)
        db.execute("INSERT INTO market_fills VALUES('a','X','manual','buy',30,?,1000,5,?)",
                   (SCALE, json.dumps({"book": fill["libro_chf"]})))
        self.assertEqual(metadata(db, snap), {("ampliados", 1): ("manual", "a", None)})
        db.execute("UPDATE market_fills SET gross=1001")
        with self.assertRaisesRegex(ValueError, "difieren"):
            metadata(db, snap)
        db.execute("DELETE FROM market_fills")
        with self.assertRaisesRegex(ValueError, "Faltan"):
            metadata(db, snap)
