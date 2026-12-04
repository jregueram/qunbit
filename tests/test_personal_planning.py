import unittest
from datetime import date
from backend.personal_planning import analyze, advise, occurrences, scenario, validate_plan


def plan(kind, name, amount, **values):
    return validate_plan(dict(kind=kind,id=name,name=name,amount=amount,currency="EUR",date="2026-03-01",**values))


class PersonalPlanningTests(unittest.TestCase):
    def setUp(self):
        self.book=dict(month="2026-03",as_of="2026-03-15",accounts=[
            dict(id="bank",kind="bank",currency="EUR",balance="305.25"),
            dict(id="wallet",kind="cash",currency="EUR",balance="0"),
            dict(id="other",kind="bank",currency="CHF",balance="50000")],
            flows={"EUR":{"income":"100","expense":"24.75"}},movements=[],plans=[])

    def test_calendar_keeps_anchor_and_leap_dates(self):
        monthly=validate_plan(dict(kind="subscription", amount="100",currency="EUR",name="A",date="2024-01-31"))
        self.assertEqual(list(occurrences(monthly,date(2024,2,1),date(2024,3,31))),[date(2024,2,29),date(2024,3,31)])

    def test_forecast_does_not_spend_foreign_balances(self):
        self.book["plans"]=[plan("bill","Luz","306.50"),plan("subscription","Software","20",status="paid")]
        data=analyze(self.book)
        self.assertEqual(data["by_currency"]["EUR"]["forecast"],"-1.25")
        self.assertEqual(data["by_currency"]["CHF"]["forecast"],"50000.00")
        self.assertEqual(data["obligations"][0]["state"],"vencida")
        self.assertTrue(any(a["kind"]=="liquidity" for a in data["alerts"]))
        self.assertIn("306.50", advise(self.book,"¿Qué facturas tengo?")["answer"])

    def test_confirmed_partial_payment_and_reversal(self):
        self.book["plans"]=[plan("bill","Luz","30")]
        payment=dict(date="2026-03-10",kind="expense",currency="EUR",amount="10",category="Casa",plan_id="Luz",due_date="2026-03-01")
        self.book["movements"]=[payment]
        self.assertEqual(analyze(self.book)["obligations"][0]["remaining"],"20.00")
        self.book["movements"].append(dict(payment,sign=-1))
        self.assertEqual(analyze(self.book)["obligations"][0]["remaining"],"30.00")

    def test_budget_reversal_and_transfer(self):
        self.book["plans"]=[plan("budget","Comida","100",category="Mercado")]
        event=dict(date="2026-03-01",kind="expense",currency="EUR",amount="45",category="Mercado")
        self.book["movements"]=[event,dict(event,sign=-1),dict(event,kind="transfer"),dict(event,amount="6")]
        self.assertEqual(analyze(self.book)["budgets"][0]["remaining"],"94.00")

    def test_simulation_respects_floor_and_releases_no_payment(self):
        self.book["as_of"]="2026-03-01"
        self.book["plans"]=[plan("automation","a","200",account="bank",destination="wallet",minimum_balance="100"),
                            plan("automation","b","20",account="bank",destination="wallet",minimum_balance="100")]
        simulations=analyze(self.book)["automations"]
        self.assertEqual([x["eligible"] for x in simulations],[True,False])
        self.assertEqual(self.book["accounts"][0]["balance"],"305.25")

    def test_goals_and_amortization(self):
        self.book["plans"]=[plan("goal","Viaje","1200",saved="240",end_date="2026-12-31"),
                            plan("debt","Préstamo","1000",apr="12",payment="100")]
        data=analyze(self.book)
        self.assertEqual(data["goals"][0]["remaining"],"960.00")
        self.assertEqual(data["debts"][0]["months"],11)

    def test_scenario_identifies_assumptions(self):
        output=scenario(self.book,dict(currency="EUR",months=2,income_change_pct=-20,one_off_expense="5"))
        self.assertEqual(output["scenarios"][0]["closing_balance"],"410.75")
        self.assertEqual(len(output["scenarios"]),3)

    def test_invalid_inputs(self):
        for value in ("NaN","Inf","0.001","-1",True):
            with self.assertRaises(ValueError):
                plan("budget","Inválido",value)
        with self.assertRaises(ValueError):
            plan("bill","Inválido","10",end_date="2025-01-01")

    def test_accounting_splits_and_monthly_habits(self):
        self.book["plans"]=[plan("budget","Comida","100",category="Mercado")]
        recurring=dict(account="bank",kind="expense",currency="EUR",amount="30",category="Mixto",description="Proveedor",
                       splits=[dict(category="Mercado",amount="12"),dict(category="Casa",amount="18")])
        self.book["movements"]=[dict(recurring,date=f"2026-{m:02}-01",id=f"p{m}") for m in (1,2,3)]
        data=analyze(self.book)
        self.assertEqual(data["budgets"][0]["spent"],"12.00")
        self.assertEqual(data["habits"][0]["last_amount"],"30.00")
        self.book["movements"].append(dict(self.book["movements"][1],date="2026-03-10",sign=-1))
        self.assertEqual(analyze(self.book)["habits"],[])
