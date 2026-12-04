import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from decimal import Decimal as D

from market_replay import episode_bbo_forward as m
from paper_trading.v2_market import Book, SCALE, stamp


def quote(at, mid=10):
    return Book(D(mid)-1,D(mid)+1,D(2),D(3),at,at,at)


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.wallet = sqlite3.connect(self.root/"paper_v2.sqlite3")
        self.addCleanup(self.wallet.close)
        self.wallet.row_factory = sqlite3.Row
        self.wallet.executescript("""
            CREATE TABLE funding(id TEXT,asset TEXT,units INTEGER,value_cents INTEGER,at TEXT);
            CREATE TABLE fills(asset TEXT,side TEXT,units INTEGER,at REAL);
            CREATE TABLE market_fills(wallet_asset TEXT,side TEXT,units INTEGER,at REAL,
                market_key TEXT,request_id TEXT,origin TEXT,receipt TEXT);
        """)
        self.wallet.execute("INSERT INTO funding VALUES('origin','CHF',1000000,1000000,?)",(stamp(m.START-100),))
        self.wallet.commit()
        self.db = sqlite3.connect(self.root/"study.sqlite3")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        m.init(self.root,self.db,m.START-1)
        self.t = m.START
        self.calls = []

    def add(self, at, market="gate:A_USDT", side="buy", origin="automatic", asset=None):
        asset = asset or "@"+market
        seq = self.wallet.execute("SELECT coalesce(max(rowid),0)+1 FROM market_fills").fetchone()[0]
        venue,symbol = market.split(":")
        r = dict(id="M-r"+str(seq),market_key=market,side=side,origin=origin,quantity="1",
                 at=stamp(at),source=venue+" · "+symbol,native_book=quote(at).record())
        self.wallet.execute("INSERT INTO market_fills VALUES(?,?,?,?,?,?,?,?)",
                            (asset,side,SCALE,at,market,"r"+str(seq),origin,json.dumps(r)))
        self.wallet.commit()

    def fetch(self, venue, symbol):
        self.calls.append((self.t,venue,symbol))
        return quote(self.t,11)

    def visit(self, t, fetch=None):
        self.t = t
        m.sync(self.wallet,self.db,t)
        m.take_due(self.db,lambda:self.t,fetch or self.fetch)

    def test_sold_partial_and_manual_openings_and_final_only(self):
        self.add(m.START,origin="manual")
        self.add(m.START+1)
        self.add(m.START+2,side="sell")
        self.add(m.START+3,side="sell")
        self.add(m.START+300)
        self.visit(m.START+5)
        self.assertEqual(len(self.calls),0)
        self.visit(m.START+901)
        self.visit(m.START+902)
        self.visit(m.START+1201)
        self.assertEqual(len(self.calls),2)
        statements=[]
        self.db.set_trace_callback(statements.append)
        early = m.report(self.db,self.t)
        self.db.set_trace_callback(None)
        self.assertIn("point IS NOT NULL AS captured",statements[0])
        self.assertFalse(any("SELECT e.*" in s or "e.initial," in s or "e.point," in s for s in statements))
        self.assertNotIn("cambio_medio_nativo_pct",early)
        self.assertEqual(early["cobertura_por_origen"]["manual"]["puntual"],1)
        self.assertEqual(early["cerradas_al_horizonte"],{"puntual":1})
        self.assertEqual(early["abiertas_al_horizonte"],{"puntual":1})
        with self.assertRaisesRegex(ValueError,"lectura"):
            m.finish(self.db,self.root,m.FINAL-1)
        result = m.finish(self.db,self.root,m.FINAL)
        self.assertEqual(D(result["cambio_medio_nativo_pct"]),D(10))
        self.assertFalse(self.db.execute("SELECT 1 FROM pending_anchor").fetchall())
        self.assertEqual(json.loads((self.root/"informe_final.json").read_text(encoding="utf-8")),result)

    def test_preexisting_inventory_funding_and_core_exclude_extra_buys(self):
        self.wallet.execute("INSERT INTO funding VALUES('deposit','BTC',?,?,?)",(SCALE,1000,stamp(m.START-20)))
        self.add(m.START,market="kraken:XXBTZUSD",asset="BTC")
        self.wallet.execute("INSERT INTO fills VALUES('BTC','sell',?,?)",(2*SCALE,m.START+10))
        self.add(m.START+30,market="kraken:XXBTZUSD",asset="BTC")
        self.add(m.START-10,"gate:B_USDT")
        self.add(m.START+10,"gate:B_USDT")
        self.add(m.END,"gate:AFTER")
        ops=m.opening_events(self.wallet,m.FINAL)
        self.assertEqual([o["opened"] for o in ops],[m.START+30])

    def test_restart_after_window_and_unsupported_stay_in_denominator(self):
        self.add(m.START,"mexc:AUSDT")
        self.add(m.START,"alpaca_iex:A")
        self.add(m.START,"gate:A_USDT")
        self.visit(m.START+1200)
        r=m.report(self.db,self.t)
        self.assertEqual((r["total_aperturas"],len(self.calls)),(3,0))
        self.assertEqual(r["por_estado"],{"sin_reloj_documentado":1,"sin_adaptador":1,
                                         "apertura_recuperada_fuera_de_plazo":1})

    def test_query_budget_persists_after_interruption(self):
        for i in range(7):
            self.add(m.START,market=f"gate:S{i}_USDT")
        for offset in range(0,61):
            self.visit(m.START+900+offset)
        self.assertEqual(len(self.calls),6)
        self.assertEqual([call[0]-m.START for call in self.calls],[900,905,910,915,920,925])
        self.assertEqual(m.report(self.db,self.t)["por_estado"],{"puntual":6,"sin_cuota":1})
        self.add(m.START+1000,"gate:BLOCK_USDT")
        # A new SQLite connection sees the quota and cannot spend it again.
        with closing(sqlite3.connect(self.root/"study.sqlite3")) as other:
            other.row_factory=sqlite3.Row
            m.sync(self.wallet,other,m.START+1900)
            self.t=m.START+1900
            m.take_due(other,lambda:self.t,self.fetch)
        self.assertEqual(len(self.calls),6)

    def test_each_failed_or_interrupted_attempt_consumes_quota(self):
        self.add(m.START)
        m.sync(self.wallet,self.db,m.START+900)
        e=self.db.execute("SELECT * FROM episodes").fetchone()
        m.reserve(self.db,e,"gate",m.START+900)  # interruption before the response
        def stale(venue,symbol):
            self.calls.append((self.t,venue,symbol))
            return quote(m.START+899)
        for offset in (901,905,910,955):
            self.visit(m.START+offset,stale)
        r=m.report(self.db,m.START+960)
        self.assertEqual(r["peticiones_por_resultado"],{"interrumpida":1,"fecha_o_libro_invalido":1})
        self.assertEqual(len(self.calls),1)
        self.assertEqual(r["por_estado"],{"fecha_o_libro_invalido":1})

    def test_late_response_is_not_a_point(self):
        self.add(m.START)
        def late(venue,symbol):
            self.t+=3
            return quote(self.t)
        self.visit(m.START+959,late)
        self.assertEqual(m.report(self.db,self.t)["por_estado"],{"tardia":1})
        self.assertIsNone(self.db.execute("SELECT point FROM episodes").fetchone()[0])

    def test_kraken_checks_exact_returned_pair_and_only_one_call(self):
        levels={"bids":[["9","1",m.START]],"asks":[["11","1",m.START]]}
        with patch.object(m,"request_json",return_value={"error":[],"result":{"wrong":levels}}) as req:
            with self.assertRaisesRegex(ValueError,"otro par"):
                m.public_book("kraken","X")
            req.assert_called_once()
        with patch.object(m,"request_json",return_value={"error":[],"result":{"X":levels}}):
            self.assertEqual(m.public_book("kraken","X").mid,10)
        with patch.object(m,"market_book") as req:
            with self.assertRaises(ValueError):
                m.public_book("mexc","XUSDT")
            req.assert_not_called()

    def test_watch_recovers_long_pause_and_completes_once(self):
        self.add(m.START)
        self.t=m.START-20
        sleeps=[]
        def jump(_):
            sleeps.append(self.t)
            self.t=m.START+30 if self.t<m.START else m.FINAL+7200
        m.watch(self.root,clock=lambda:self.t,sleep=jump,fetch=self.fetch)
        self.assertEqual(len(sleeps),2)
        self.assertEqual(self.calls,[])
        output=self.root/m.PRIVATE/"informe_final.json"
        original=output.read_bytes()
        r=json.loads(original)
        self.assertEqual(r["por_estado"],{"sin_visita_en_ventana":1})
        self.assertEqual(r["aperturas_con_ventana_solapada_por_hueco"],1)
        m.watch(self.root,clock=lambda:self.t,sleep=jump,fetch=self.fetch)
        self.assertEqual(output.read_bytes(),original)
        with closing(m.ro(self.root/m.PRIVATE/m.FILE)) as saved:
            self.assertEqual(saved.execute("SELECT count(*) FROM pending_anchor").fetchone()[0],0)

    def test_gap_uses_last_successful_poll_across_restart(self):
        m.heartbeat(self.db,m.START)
        m.heartbeat(self.db,m.START+9)
        with closing(sqlite3.connect(self.root/"study.sqlite3")) as restarted:
            for offset in (32,62,93,93):
                m.heartbeat(restarted,m.START+offset)
            self.assertEqual(restarted.execute("SELECT first,last FROM gaps").fetchall(),
                             [(m.START+62,m.START+93)])


if __name__=="__main__":
    unittest.main()
