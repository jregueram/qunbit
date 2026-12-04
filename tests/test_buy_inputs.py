import json
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.verdicts import readonly
from engines.quantum.physical import bar_hash
from market_replay.archive_buy_inputs import Companion, freeze
from paper_trading.buy_inputs import core_inputs, verify
from paper_trading.export_orders import write_export
from paper_trading.universe_strategy import automatic_id
from paper_trading.v2_market import stamp


class BuyInputs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.wallet = self.directory / "paper_v2.sqlite3"
        self.history = self.directory / "universe-strategy.sqlite3"
        self.key = "gate:TEST_USDT"
        self.now = 1800000001.0
        self.bars = [[int(self.now)-1-(31-i)*300,50.+i,self.now] for i in range(32)]
        source = "Gate TEST_USDT · cierres 5 min USDT"
        self.fingerprint = bar_hash(self.key,source,self.bars)
        request = automatic_id(self.key,self.fingerprint,"buy")
        self.book = dict(bid="99", ask="101", bid_at=self.now, ask_at=self.now, received_at=self.now)
        self.signal = dict(source=source, window=13, rule="momentum", rule_edge_pct=100*(100/69-1),
                           quote_currency="USDT", native_book=self.book,
                           last_closes=[dict(close_at=t,price=p,known_at=k) for t,p,k in self.bars[-5:]])
        self.buy = dict(id="M-"+request, origin="automatic", side="buy", at=stamp(self.now+1),
                        asset="TEST",market_key=self.key, cycle=None,quote_currency="USDT",quantity="1",
                        gross_chf=90.,fee_chf=.1,source=source,
                        committee=dict(input_hash=self.fingerprint,asset=self.key,side="buy",decision_at=self.now,
                                       expires_at=self.now+30,signal_evidence=self.signal))
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("CREATE TABLE bars(market,close_at INTEGER,close_price REAL,known REAL)")
            db.executemany("INSERT INTO bars VALUES(?,?,?,?)",[(self.key,*r) for r in self.bars])
        with closing(sqlite3.connect(self.wallet)) as db, db:
            db.executescript("""
                CREATE TABLE fills(id INTEGER PRIMARY KEY,cycle,asset,side,at);
                CREATE TABLE market_fills(request_id,market_key,at,origin,side,receipt);
                CREATE TABLE funding(id,asset,units,value_cents,at);
                CREATE TABLE scans(cycle,report);
                CREATE TABLE cycles(id,books);
                CREATE TABLE automatic_signals(cycle,asset,side,bar_hash);
                CREATE TABLE strategy_bars(source,closed_at,asset,price,known_at);
            """)
            db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?,?)",
                       (request,self.key,self.now+1,"automatic","buy",json.dumps(self.buy)))

    def test_confirmed_buy_survives_history_purge_and_export_restart(self):
        engine = SimpleNamespace(directory=self.directory, _conn=lambda:closing(readonly(self.wallet)),
                                 _iter_orders=lambda db, **_: [json.loads(r[0]) for r in
                                                              db.execute("SELECT receipt FROM market_fills")])
        file = self.directory / "operaciones.json"
        def produce():
            self.assertEqual(write_export(engine,file),1)
            return json.loads(file.read_bytes())["operations"][0]["buy_rule_inputs"]
        first = produce()
        self.assertTrue(verify(first))
        self.assertEqual((len(first["bars"]),first["window"],first["input_hash"]), (32,13,self.fingerprint))
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("DELETE FROM bars")
        self.assertEqual(produce(),first)
        self.assertEqual(freeze(self.directory,1)["verified"][0]["buy_rule_inputs"],first)
        tampered = deepcopy(first)
        tampered["bars"][1][1] += .01  # Even data outside the selected window are bound by the hash.
        self.assertFalse(verify(tampered))
        self.assertFalse(verify({**first,"edge_pct":0.1}))
        self.assertFalse(verify({**first,"order_id":"M-other"}))
        for rule, midpoint, edge in (("breakout", 100, 100 / 81 - 1),
                                     ("reversion", 70, 75 / 70 - 1),
                                     ("ma_cross", 100, 79.5 / 75 - 1)):
            with self.subTest(rule=rule):
                book = {**first["book"],"bid":str(midpoint-1),"ask":str(midpoint+1)}
                self.assertTrue(verify({**first,"rule":rule,"book":book,"edge_pct":100*edge}))

    def test_missing_legacy_or_future_or_inconsistent_inputs_are_not_relabelled(self):
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("UPDATE bars SET known=? WHERE close_at=?", (self.now+3,self.bars[5][0]))
        self.assertEqual(freeze(self.directory,1)["verified"],[])
        with closing(sqlite3.connect(self.wallet)) as db, db:
            for kind, committee in [("antigua",{}),("parcial",{"signal_evidence":{"rule":"momentum"}})]:
                row = {**self.buy,"id":"M-"+kind,"committee":committee}
                db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?,?)",
                           (kind,self.key,self.now+1,"automatic","buy",json.dumps(row)))
            for kind, side in [("automatic","sell"),("manual","buy")]:
                row = {**self.buy,"origin":kind,"side":side}
                db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?,?)",
                           ("excluded",self.key,self.now+1,kind,side,json.dumps(row)))
        report = freeze(self.directory,5)
        self.assertEqual((report["purchases"],len(report["insufficient"])), (3,3))

    def test_companion_reacts_only_to_changes_and_hands_over_to_native_export(self):
        source = self.directory / "operaciones.json"
        target = self.directory / "copia.json"
        header = dict(mode="paper",currency="CHF",schema_version=1,generated_at=stamp(self.now),
                      operations=[self.buy],totals={"operations":1})
        source.write_text(json.dumps(header), encoding="utf-8")
        original = source.read_bytes()
        follower = Companion(self.directory, source, target)
        self.assertFalse(follower.update())
        first = json.loads(target.read_bytes())
        self.assertEqual(first["companion_source_sha256"],hashlib.sha256(original).hexdigest())
        self.assertTrue(verify(first["operations"][0]["buy_rule_inputs"]))
        self.assertEqual(original,source.read_bytes())
        last_write = target.stat().st_mtime_ns
        with patch.object(follower,"publish",side_effect=AssertionError("Recopia innecesaria")):
            self.assertFalse(follower.update())
        restarted = Companion(self.directory,source,target)
        with patch.object(restarted,"publish",side_effect=AssertionError("Recopia tras reinicio")):
            self.assertFalse(restarted.update())
        self.assertEqual(last_write,target.stat().st_mtime_ns)
        del first["companion_source_sha256"]
        first["buy_rule_inputs_version"] = 1
        source.write_text(json.dumps(first),encoding="utf-8")
        # A previous native exporter already preserved buy inputs, but still needed
        # the companion to preserve BTC reference books for every expanded fill.
        self.assertTrue(follower.update())
        self.assertFalse(follower.btc_native)
        first["btc_reference_capture_version"] = 1
        source.write_text(json.dumps(first),encoding="utf-8")
        follower.follow()
        final = json.loads(target.read_bytes())
        self.assertEqual(final.pop("companion_source_sha256"),hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertEqual(final,first)

    def test_companion_never_overwrites_source_and_publishes_atomically(self):
        source = self.directory / "operaciones.json"
        target = self.directory / "copia.json"
        with self.assertRaisesRegex(ValueError,"distinta"):
            Companion(self.directory,source,source)
        report = dict(mode="paper",currency="CHF",schema_version=1,operations=[self.buy],totals={"operations":1})
        source.write_text(json.dumps(report),encoding="utf-8")
        follower = Companion(self.directory,source,target)
        self.assertFalse(follower.update())
        first = target.read_bytes()
        source.write_text(json.dumps({**report, "generated_at":stamp(self.now)}),encoding="utf-8")
        with patch("market_replay.archive_buy_inputs.os.replace",side_effect=PermissionError("ocupado")):
            with self.assertRaises(PermissionError):
                follower.update()
        self.assertEqual(target.read_bytes(),first)
        self.assertEqual(list(self.directory.glob(".copia.json.*.tmp")),[])
        self.assertFalse(follower.update())
        self.assertNotEqual(target.read_bytes(),first)

    def test_core_history_keeps_recorded_and_reconstructed_fingerprints_distinct(self):
        h = dict(bars=32,source="Kraken",interval_s=300,first_close_at=stamp(self.bars[0][0]),
                 last_close_at=stamp(self.bars[-1][0]),latest_received_at=stamp(self.now))
        chosen = dict(asset="BTC",side="buy",rule="momentum",window=13,edge_pct=self.signal["rule_edge_pct"])
        receipt = {"id":"1","cycle":10,"asset":"BTC"}
        with closing(sqlite3.connect(self.wallet)) as db, db:
            db.execute("INSERT INTO fills VALUES(1,10,'BTC','buy',?)",(self.now,))
            db.execute("INSERT INTO scans VALUES(10,?)",(json.dumps({"BTC":{"selected":chosen,"history":h}}),))
            db.execute("INSERT INTO cycles VALUES(10,?)",(json.dumps({"BTC":self.book}),))
            db.executemany("INSERT INTO strategy_bars VALUES('Kraken',?,'BTC',?,?)",self.bars)
            p = core_inputs(receipt,db)
            self.assertTrue(verify(p))
            self.assertEqual(p["hash_origin"],"reconstructed")
            db.execute("INSERT INTO automatic_signals VALUES(10,'BTC','buy',?)",
                       (bar_hash("BTC","Kraken",self.bars),))
            recorded = core_inputs(receipt,db)
            self.assertTrue(verify(recorded))
            self.assertEqual(recorded["hash_origin"],"decision")
            db.execute("UPDATE automatic_signals SET bar_hash='wrong'")
            self.assertFalse(verify(core_inputs(receipt,db)))
