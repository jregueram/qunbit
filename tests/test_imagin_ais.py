import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import uuid4

from backend.imagin_ais import bank_action, bank_data
from backend.personal_api import serve
from backend.personal_finance import FinanceError, PersonalFinance


class ProviderFixture:
    redirect="https://fixture.invalid/index.html"
    def __init__(self):
        self.uid=str(uuid4())
        self.session=str(uuid4())
        self.calls=[]
        self.environment="PRODUCTION"
        self.amount="140.01"
    def call(self,method,path,body=None):
        self.calls.append((method,path))
        if path=="/application":
            return dict(active=True,environment=self.environment,services=["AIS"],redirect_urls=[self.redirect])
        if path.startswith("/aspsps?"):
            return dict(aspsps=[dict(country="ES",name="Imagin",psu_types=["personal"],maximum_consent_validity=9000)])
        if path=="/auth":
            assert body["access"]["balances"] is True and body["access"]["transactions"] is False
            self.state=body["state"]
            return dict(url="https://auth.enablebanking.com/ais/start?sessionid=fake")
        if path=="/sessions":
            return dict(session_id=self.session,aspsp={"country":"ES","name":"imagin"},psu_type="personal",
                accounts=[dict(uid=self.uid,identification_hash="stable-test-reference")],
                access=dict(balances=True,transactions=False,valid_until=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()))
        if path=="/accounts/"+self.uid+"/balances":
            return dict(balances=[dict(balance_type="ITBD",balance_amount=dict(currency="CHF",amount=self.amount))])
        if method=="DELETE" and path=="/sessions/"+self.session:return {}
        raise AssertionError(path)


class ImaginTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.book=PersonalFinance(d.name)
        self.client=ProviderFixture()
        self.today=datetime.now(timezone.utc).date().isoformat()
    def action(self,action,name="holder",**body):
        return bank_action(self.book,name,dict(action=action,**body),self.client)
    def test_owner_state_balance_refresh_disconnect_and_privacy(self):
        self.action("bank_start")
        reply=dict(state=self.client.state,code="one-use-code")
        with self.assertRaises(FinanceError): self.action("bank_finish","another",**reply)
        self.action("bank_finish",**reply)
        with self.assertRaises(FinanceError): self.action("bank_finish",**reply)
        self.action("bank_sync")
        self.client.amount="151.02"
        self.action("bank_sync")
        data=serve(self.book.path.parent,"holder","GET",{"month":self.today[:7]}, {})
        self.assertEqual(len(data["accounts"]),1)
        self.assertEqual(data["valuation"]["covered_total"],"151.02")
        self.assertEqual(data["flows"],{})
        self.assertTrue(data["accounts"][0]["read_only"])
        exported=serve(self.book.path.parent,"holder","POST",{},dict(action="export"))
        self.assertNotIn(self.client.uid,str(exported))
        self.assertNotIn(self.client.session,str(exported))
        self.assertEqual(len(exported["bank_balances"]),1)
        self.action("bank_disconnect")
        self.assertFalse(bank_data(self.book,"holder",self.today)["linked"])
        with self.assertRaises(FinanceError): self.action("bank_sync")
        self.assertFalse(bank_data(self.book,"another",self.today)["accounts"])
    def test_sandbox_excluded(self):
        self.client.environment="SANDBOX"
        with self.assertRaises(FinanceError):self.action("bank_start")
        self.assertEqual(self.client.calls,[("GET","/application")])
