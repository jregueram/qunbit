"""Acceptance cases for the personal book, independent from the paper wallet."""
import tempfile
import unittest
from pathlib import Path
from backend.personal_finance import PersonalFinance, FinanceError


class PersonalBookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.book = PersonalFinance(self.root)
        self.owner = "test-holder"

    def post(self, action, **fields):
        return self.book.apply(self.owner, {"action": action, **fields})

    def account(self, key, currency, amount):
        return self.post("account", id=key, name=key, currency=currency,
                         opening=amount, kind="bank", date="2026-12-01")

    def test_internal_transfer_and_retry(self):
        self.account("cash-eu", "EUR", "300.00")
        self.account("cash-ch", "CHF", "0")
        tx = dict(id="transfer-1", kind="transfer", date="2026-12-03",
                  account="cash-eu", destination="cash-ch", amount="100.00",
                  received="94.50", fee="1.00", category="Cambio", description="Viaje")
        self.post("movement", **tx)
        self.post("movement", **tx)
        with self.assertRaises(FinanceError):
            self.post("movement", **dict(tx, received="99"))
        snapshot = self.book.summary(self.owner, "2026-12")
        balances = {a["id"]: a["balance"] for a in snapshot["accounts"]}
        self.assertEqual(balances, {"cash-eu": "199.00", "cash-ch": "94.50"})
        self.assertEqual(snapshot["flows"]["EUR"]["expense"], "1.00")
        self.assertEqual(snapshot["flows"]["EUR"]["income"], "0.00")
        self.assertEqual(self.book.summary("other-holder", "2026-12")["accounts"], [])

    def test_precision_and_rollback(self):
        self.account("wallet", "JPY", "100")
        with self.assertRaises(FinanceError):
            self.post("movement", id="fraction", kind="expense", date="2026-12-01",
                      account="wallet", amount="0.001", category="Otros", description="Prueba")
        self.assertEqual(self.book.summary(self.owner, "2026-12")["accounts"][0]["balance"], "100")

    def test_statement_import_is_atomic_and_idempotent(self):
        self.account("cash-eu","EUR","50")
        data=dict(account="cash-eu",format="csv",
                  content="date,amount,external_id,description\n2026-12-01,10,w,Salario\n2026-12-02,-1.23,r,Recibo")
        self.assertEqual(self.post("import",**data)["added"],2)
        self.assertEqual(self.post("import",**data)["duplicates"],2)
        with self.assertRaises(FinanceError):
            self.post("import",account="cash-eu",format="csv",
                      content="date,amount,external_id\n2026-12-04,10,first\n2026-12-04,0.001,invalid")
        self.assertEqual(self.book.summary(self.owner,"2026-12")["accounts"][0]["balance"],"58.77")

    def test_reversal_keeps_previous_month_and_audit(self):
        self.account("cash-eu","EUR","100")
        self.post("movement",id="gasto",kind="expense",date="2026-12-10",account="cash-eu",amount="9.90",
                  description="Texto confidencial de prueba")
        self.post("reverse",id="gasto",movement="gasto",date="2027-01-03",reason="Reembolsado")
        self.assertEqual(self.book.summary(self.owner,"2026-12")["accounts"][0]["balance"],"90.10")
        self.assertEqual(self.book.summary(self.owner,"2027-01")["accounts"][0]["balance"],"100.00")
        self.assertNotIn(b"Texto confidencial",self.book.path.read_bytes())

    def test_categories_reconciliation_and_splits(self):
        self.account("cash-eu","EUR","100")
        self.post("category_rule",id="rule",merchant="Tienda",category="Alimentación")
        self.post("movement",id="compra",kind="expense",date="2026-12-10",account="cash-eu",
                  amount="20",description="Tienda",splits=[{"category":"Casa","amount":"5"},{"category":"Alimentación","amount":"15"}])
        self.post("reconcile",id="compra",movement="compra",status="reconciled")
        tx=self.book.summary(self.owner,"2026-12")["movements"][0]
        self.assertEqual((tx["reconciliation"],tx["category"]),("reconciled","Alimentación"))
        with self.assertRaises(FinanceError):
            self.post("movement",id="invalid",kind="expense",date="2026-12-10",account="cash-eu",amount="20",
                      splits=[{"category":"Casa","amount":"5"}])

    def test_bill_requires_matching_posting_and_due_date(self):
        self.account("cash-eu","EUR","100")
        self.post("plan",id="rent",kind="bill",date="2026-12-03",name="Renta",currency="EUR",amount="50")
        tx=dict(id="pay",kind="expense",date="2026-12-04",account="cash-eu",amount="50",plan_id="rent")
        with self.assertRaises(FinanceError):
            self.post("movement",**tx,due_date="2026-12-04")
        self.post("movement",**tx,due_date="2026-12-03")
        posted=self.book.summary(self.owner,"2026-12")["movements"][0]
        self.assertEqual((posted["plan_id"],posted["due_date"]),("rent","2026-12-03"))

    def test_category_spend_reconciles_splits_fees_and_later_reversal_by_currency(self):
        from decimal import Decimal
        self.account("eu","EUR","100.00")
        self.account("jp","JPY","3000")
        self.post("movement",id="gasto",kind="expense",date="2026-12-02",account="eu",amount="9.99",fee="0.31",
                  splits=[{"category":"Casa","amount":"4.09"},{"category":"Viajes","amount":"5.90"}])
        self.post("movement",id="tr",kind="transfer",date="2026-12-02",account="eu",destination="jp",
                  amount="20.00",received="3000",fee="0.20")
        self.post("movement",id="ing",kind="income",date="2026-12-03",account="jp",amount="480",fee="2")
        self.post("reverse",id="gasto",movement="gasto",date="2027-01-03",reason="Reembolsado")
        dec=self.book.summary(self.owner,"2026-12")
        jan=self.book.summary(self.owner,"2027-01")
        for snap in (dec,jan):
            for code,groups in snap["category_spending"].items():
                self.assertEqual(sum(Decimal(g["net"]) for g in groups),Decimal(snap["flows"][code]["expense"]))
        self.assertEqual({g["category"]:g["net"] for g in dec["category_spending"]["EUR"]},
                         {"Viajes":"5.90","Casa":"4.09","Comisiones":"0.51"})
        self.assertEqual(dec["category_spending"]["JPY"][0]["net"],"2")
        self.assertTrue(all(g["entries"][0]["sign"]==-1 for g in jan["category_spending"]["EUR"]))
        self.assertEqual(self.book.summary(self.owner,"2027-01","2027-01-02")["category_spending"],{})
