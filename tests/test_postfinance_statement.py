"""Imported balances are dated observations, never a cash flow."""
import tempfile
import unittest
from pathlib import Path
from backend.personal_finance import FinanceError, PersonalFinance


class PostFinanceStatements(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.book=PersonalFinance(Path(temp.name))
        self.base=dict(action="statement_balance",account_hash="f"*64,last_four="1234",currency="CHF",
                       amount="189.98",date="2025-03-05",bank_iid="09000")

    def snapshot(self):
        return self.book.summary("fixture","2025-03")

    def test_latest_observation_is_unique_and_not_income(self):
        for body in (self.base,self.base,dict(self.base,date="2025-03-01",amount="10.00")):
            self.book.apply("fixture",body)
        self.assertEqual(self.snapshot()["flows"],{})
        accounts=self.snapshot()["accounts"]
        self.assertEqual(len(accounts),1)
        self.assertEqual(accounts[0]["balance"],"189.98")
        self.assertTrue(accounts[0]["read_only"])
        self.assertEqual(self.book.summary("fixture","2025-02")["accounts"],[])
        self.assertEqual(self.book.summary("other","2025-03")["accounts"],[])
        with self.assertRaises(FinanceError):
            self.book.apply("fixture",dict(self.base,amount="999.00"))

    def test_linked_manual_balance_keeps_only_subsequent_postings(self):
        self.book.apply("fixture",dict(action="account",kind="bank",name="Cuenta",id="b",currency="CHF",opening="100",date="2025-02-01"))
        for key,when in (("x","2025-03-01"),("y","2025-03-06")):
            self.book.apply("fixture",dict(action="movement",id=key,kind="expense",date=when,account="b",amount="4.00"))
        self.book.apply("fixture",dict(self.base,account="b"))
        self.book.apply("fixture",self.base)
        account,=self.snapshot()["accounts"]
        self.assertEqual((account["id"],account["balance"],account["statement_date"]),("b","185.98","2025-03-05"))
        self.assertEqual(self.snapshot()["flows"]["CHF"]["expense"],"8.00")
        self.assertEqual(self.book.summary("fixture","2025-02")["accounts"][0]["balance"],"100.00")

    def test_rejects_raw_identifier_wrong_bank_date_currency_or_amount(self):
        for updates in (dict(iban="CH00123"),dict(bank_iid="02300"),dict(date="2025-02-30"),dict(date="2099-01-01"),
                        dict(currency="XXX"),dict(currency=[]),dict(amount="NaN"),dict(account_hash="bad"),dict(last_four="xyz")):
            with self.subTest(updates=updates),self.assertRaises(FinanceError):
                self.book.apply("fixture",dict(self.base,**updates))
        self.assertEqual(self.snapshot()["accounts"],[])
