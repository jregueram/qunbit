import unittest,tempfile,sqlite3
from contextlib import closing
from pathlib import Path
from decimal import Decimal as D
from paper_trading.native_currency import Settlement,NativeInputError
from paper_trading.native_shadow_journal import ShadowJournal
class NativeJournal(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"native-currency-shadow.sqlite3"
        self.j=ShadowJournal(self.path)
        self.opening=dict(source_digest="a"*64,cutover_id="example-cut",cash={("mexc","USDT"):D(20),("kraken","USD"):D(30)},positions={})
    def fill(self,qty="10",side="buy"):
        return Settlement("mexc","TESTUSDT","TEST","USDT",side,D(qty),D(1),D(qty),D(".05"))
    def test_opening_idempotent_after_restart(self):
        self.assertEqual(self.j.initialize(**self.opening),"initialized")
        self.assertEqual(ShadowJournal(self.path).initialize(**self.opening),"already_initialized")
        self.assertEqual(self.j.snapshot(),(self.opening["cash"],{}))
    def test_opening_conflict(self):
        self.j.initialize(**self.opening)
        with self.assertRaisesRegex(NativeInputError,"opening_conflict"):self.j.initialize(**dict(self.opening,cutover_id="different"))
    def test_repeat_fill_no_double_spend(self):
        self.j.initialize(**self.opening);f=self.fill()
        self.assertEqual(self.j.record("unique",f),"recorded")
        self.assertEqual(ShadowJournal(self.path).record("unique",f),"already_recorded")
        cash,pos=self.j.snapshot();self.assertEqual(cash[("mexc","USDT")],D("9.95"));self.assertEqual(pos[("mexc","TESTUSDT","TEST")],D(10))
    def test_request_conflict(self):
        self.j.initialize(**self.opening);self.j.record("unique",self.fill())
        with self.assertRaisesRegex(NativeInputError,"request_conflict"):self.j.record("unique",self.fill("2"))
    def test_rollback_insufficient_cash(self):
        self.j.initialize(**self.opening);before=self.j.snapshot()
        with self.assertRaisesRegex(NativeInputError,"native_funds"):self.j.record("bad",self.fill("21"))
        self.assertEqual(self.j.snapshot(),before)
        with closing(sqlite3.connect(self.path)) as c:self.assertEqual(c.execute("select count(*) from fills").fetchone()[0],0)
    def test_failure_after_writes_rolls_back(self):
        self.j.initialize(**self.opening);before=self.j.snapshot()
        with closing(sqlite3.connect(self.path)) as c,c:c.execute("CREATE TRIGGER reject_test BEFORE INSERT ON fills BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.j.record("test",self.fill())
        self.assertEqual(self.j.snapshot(),before)
    def test_no_implicit_opening(self):
        with self.assertRaisesRegex(NativeInputError,"opening_required"):self.j.record("test",self.fill())
    def test_unsupported_opening_currency(self):
        with self.assertRaisesRegex(NativeInputError,"unsupported_reference"):self.j.initialize(**dict(self.opening,cash={("kraken","CHF"):100}))
    def test_operational_path_forbidden(self):
        with self.assertRaisesRegex(NativeInputError,"shadow_path_required"):ShadowJournal(Path(self.tmp.name)/"paper_v2.sqlite3")
