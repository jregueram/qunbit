import unittest,tempfile
from pathlib import Path
from decimal import Decimal as D
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_cutover_preflight import read_snapshot,CutoverError
from paper_trading.native_currency import NativeInputError
from backend.community import Community
from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW

class Projection(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        path=self.root/"cutover-rehearsal88"/"paper_v2.sqlite3";fixture(path)
        r=read_snapshot(path);cross=Cross();cash=cash_conversion(r,row(),cross,NOW)
        plan=plan_cutover(r,now=NOW,usd_chf=cross,cash_receipt=cash,quotes={})
        install_rehearsal(path,r,plan)
        self.a=NativeRehearsalAuthority(path,account_scope="owner",clock=lambda:NOW)
    def test_owner_view(self):
        p=self.a.portfolio_view(account_scope="owner",marks={})
        self.assertEqual(p["mode"],"rehearsal")
        self.assertEqual(p["reference"],"USD")
        self.assertEqual(D(p["pnl_since_cutover_usd"]),0)
        self.assertEqual(p["balances"][0]["currency"],"USD")
        self.assertTrue(p["valuation_fresh"])
    def test_scope_isolation(self):
        with self.assertRaisesRegex(NativeInputError,"native_account_scope_mismatch"):
            self.a.portfolio_view(account_scope="member:1",marks={})
    def test_member_snapshot(self):
        community=Community(self.root/"community.sqlite3",self.root/"unused.sqlite3",clock=lambda:NOW)
        a=community.user(community.register("a@example.org","alice","long-secure-test-password-1"))
        b=community.user(community.register("b@example.org","bob","long-secure-test-password-2"))
        self.assertNotEqual(a["id"],b["id"])
        sa=community.native_rehearsal_source(a);sb=community.native_rehearsal_source(b)
        self.assertNotEqual(sa["source_sha256"],sb["source_sha256"])
        self.assertEqual(sa["source"]["cash_minor"],10000)
        with community.db(True) as db:
            db.execute("UPDATE investors SET cash=9999 WHERE id=?",(a["id"],))
        with self.assertRaisesRegex(CutoverError,"member_ledger_mismatch"):
            community.native_rehearsal_source(a)
        self.assertEqual(community.native_rehearsal_source(b),sb)
