import copy,unittest,sqlite3,tempfile
from pathlib import Path
from paper_trading.native_cutover_preflight import reconcile,fingerprint,read_snapshot,CutoverError
def fixture():
    return dict(wallet=[dict(asset="CHF",units=9489),dict(asset="@gate:X_USDT",units=100000000)],
        funding=[dict(id="genesis",asset="CHF",units=10000,value_cents=10000)],
        fills=[],market_fills=[dict(request_id="r",wallet_asset="@gate:X_USDT",side="buy",units=100000000,gross=500,fee=11)],
        instruments=[dict(wallet_asset="@gate:X_USDT",market_key="gate:X_USDT",label="X")],
        portfolio=[dict(id=1,peak=10000,day_open=10000)],cycle=[dict(id=1,equity=9990)])
class Preflight(unittest.TestCase):
    def test_exact_replay(self):
        r=reconcile(fixture())
        self.assertEqual(r["legacy_cash_minor"],9489)
        self.assertEqual(r["positions"][0]["units"],100000000)
    def test_cash_mismatch(self):
        x=fixture();x["wallet"][0]["units"]+=1
        with self.assertRaisesRegex(CutoverError,"legacy_wallet_mismatch"):reconcile(x)
    def test_fee_mismatch(self):
        x=fixture();x["market_fills"][0]["fee"]=0
        with self.assertRaises(CutoverError):reconcile(x)
    def test_duplicate_request(self):
        x=fixture();x["market_fills"]*=2
        with self.assertRaisesRegex(CutoverError,"duplicate_market_fills"):reconcile(x)
    def test_market_identity(self):
        x=fixture();x["instruments"][0]["market_key"]="mexc:OTHER"
        with self.assertRaisesRegex(CutoverError,"missing_market_identity"):reconcile(x)
    def test_fingerprint_preserves_original_units(self):
        x=fixture();y=copy.deepcopy(x);y["funding"][0]["asset"]="USD"
        self.assertNotEqual(fingerprint(x),fingerprint(y))
        self.assertEqual(fingerprint(x),fingerprint(copy.deepcopy(x)))
    def test_no_float_minor_units(self):
        x=fixture();x["wallet"][0]["units"]=9489.0
        with self.assertRaises(CutoverError):reconcile(x)
    def test_sale_replay(self):
        x=fixture();x["market_fills"].append(dict(request_id="s",wallet_asset="@gate:X_USDT",side="sell",units=100000000,gross=450,fee=10))
        x["wallet"][0]["units"]+=440;x["wallet"][1]["units"]=0
        self.assertEqual(reconcile(x)["positions"],[])
    def test_readonly_fixture(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"paper_v2.sqlite3"
            from contextlib import closing
            with closing(sqlite3.connect(p)) as c,c:
                c.executescript("""
                create table wallet(asset text,units integer);
                create table funding(id text,asset text,units integer,value_cents integer);
                create table fills(id integer,asset text,side text,units integer,gross integer,fee integer);
                create table market_fills(request_id text,wallet_asset text,side text,units integer,gross integer,fee integer);
                create table market_instruments(wallet_asset text,market_key text,label text);
                create table portfolio(id integer,peak integer,day_open integer);
                create table cycles(id integer,at real,source text,books text,equity integer);
                insert into wallet values('CHF',10000);
                insert into funding values('genesis','CHF',10000,10000);
                insert into portfolio values(1,10000,10000);
                insert into cycles values(1,1,'fixture','{}',10000);
                """)
            old=p.read_bytes()
            r=read_snapshot(p)
            self.assertEqual(r["reconciliation"]["legacy_cash_minor"],10000)
            self.assertEqual(p.read_bytes(),old)
