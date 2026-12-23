import unittest,tempfile,sqlite3
from pathlib import Path
from contextlib import closing
from decimal import Decimal as D
from dataclasses import dataclass
from paper_trading.native_currency import NativeQuote,NativeInputError
from paper_trading.v2_market import Book
from paper_trading.native_cutover_preflight import read_snapshot
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
NOW=10000.
@dataclass
class Cross:
    venue:str="kraken"
    market:str="kraken:USDCHF"
    base:str="USD"
    currency:str="CHF"
    book:Book=Book(D(".85"),D(".851"),D("1000"),D("1000"),NOW-1,NOW-1,NOW)
def row():
    return dict(venue="kraken",market_key="kraken:USDCHF",base="USD",quote="CHF",
                quantity_step=".00000001",min_quantity="5",min_quote=".5",catalog_observed_at=NOW-1,manual_available=True)
def fixture(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(path)) as c,c:
        c.executescript("""
        create table wallet(asset text,units integer);
        create table funding(id text,asset text,units integer,value_cents integer);
        create table fills(id integer,asset text,side text,units integer,gross integer,fee integer);
        create table market_fills(request_id text,wallet_asset text,side text,units integer,gross integer,fee integer);
        create table market_instruments(wallet_asset text,market_key text,label text);
        create table portfolio(id integer,peak integer,day_open integer,halted integer);
        create table cycles(id integer,at real,source text,books text,equity integer);
        insert into wallet values('CHF',10000);
        insert into funding values('genesis','CHF',10000,10000);
        insert into portfolio values(1,10000,10000,0);
        insert into cycles values(1,1,'fixture','{}',10000);
        """)
class Epoch(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"cutover-rehearsal88"/"paper_v2.sqlite3"
        fixture(self.path)
        self.r=read_snapshot(self.path)
    def plan(self):
        cross=Cross();receipt=cash_conversion(self.r,row(),cross,NOW)
        return plan_cutover(self.r,now=NOW,usd_chf=cross,cash_receipt=receipt,quotes={})
    def test_exact_paper_cash_cost(self):
        p=self.plan();c=p["legacy_cash_conversion"]
        self.assertEqual(D(c["gross_chf"])+D(c["fee_chf"])+D(c["rounding_loss_chf"]),D("100"))
        self.assertEqual(c["kind"],"paper_conversion_v1")
        self.assertGreater(D(c["received_usd"]),D("100"))
    def test_rules_stale(self):
        r=row();r["catalog_observed_at"]=NOW-21601
        with self.assertRaisesRegex(NativeInputError,"stale_cutover_rules"):cash_conversion(self.r,r,Cross(),NOW)
    def test_cash_depth(self):
        c=Cross(book=Book(D(".85"),D(".851"),D("1"),D("1"),NOW-1,NOW-1,NOW))
        with self.assertRaisesRegex(NativeInputError,"cash_depth_exceeded"):cash_conversion(self.r,row(),c,NOW)
    def test_atomic_rehearsal_idempotent(self):
        p=self.plan()
        self.assertEqual(install_rehearsal(self.path,self.r,p),"rehearsed")
        self.assertEqual(install_rehearsal(self.path,self.r,p),"already_rehearsed")
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.r["source_sha256"])
    def test_legacy_write_fenced(self):
        install_rehearsal(self.path,self.r,self.plan())
        with closing(sqlite3.connect(self.path)) as c:
            with self.assertRaises(sqlite3.IntegrityError):c.execute("update wallet set units=0")
    def test_modified_plan_rejected(self):
        p=self.plan();p["balances"][0]["amount"]="100"
        with self.assertRaisesRegex(NativeInputError,"plan_digest_mismatch"):install_rehearsal(self.path,self.r,p)
    def test_production_path_refused(self):
        p=Path(self.temp.name)/"qunbit-v02"/"paper_v2.sqlite3";fixture(p)
        with self.assertRaisesRegex(NativeInputError,"rehearsal_path_required"):install_rehearsal(p,self.r,self.plan())

    def test_retained_positions_do_not_require_forced_liquidation(self):
        from paper_trading.native_cutover_preflight import fingerprint,reconcile
        r=self.r
        r["source"]["wallet"]=[{"asset":"CHF","units":9000},{"asset":"@gate:X_USDT","units":200000000}]
        r["source"]["market_fills"]=[{"request_id":"buy","wallet_asset":"@gate:X_USDT","side":"buy","units":200000000,"gross":995,"fee":5}]
        r["source"]["instruments"]=[{"wallet_asset":"@gate:X_USDT","market_key":"gate:X_USDT","label":"X"}]
        r["source_sha256"]=fingerprint(r["source"]);r["reconciliation"]=reconcile(r["source"])
        cross=Cross();receipt=cash_conversion(r,row(),cross,NOW)
        native=NativeQuote("gate","gate:X_USDT","X","USDT",Book(D("5"),D("5.1"),D("1"),D("10"),NOW-1,NOW-1,NOW))
        peg=NativeQuote("kraken","kraken:USDTZUSD","USDT","USD",Book(D(".99"),D("1"),D("1000"),D("1000"),NOW-1,NOW-1,NOW))
        p=plan_cutover(r,now=NOW,usd_chf=cross,cash_receipt=receipt,quotes={native.market:native},usdt_usd=peg,retain_positions=True)
        self.assertIsNone(p["equity_usd_liquidation"])
        self.assertTrue(p["risk"]["new_buys_blocked"])
        self.assertEqual(p["positions"][0]["units"],200000000)
        self.assertEqual(len(p["exit_depth_shortfalls"]),1)

    def test_stale_source_never_installs_partial_epoch(self):
        p=self.plan()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE cycles SET id=2")
        with self.assertRaisesRegex(NativeInputError,"source_changed"):
            install_rehearsal(self.path,self.r,p)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='native_epoch'").fetchone())

    def test_source_snapshot_requires_transaction(self):
        from paper_trading.native_cutover_preflight import snapshot_in_transaction,CutoverError
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaisesRegex(CutoverError,"source_transaction_required"):
                snapshot_in_transaction(db)
