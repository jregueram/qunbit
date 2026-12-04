import tempfile
import unittest
from datetime import date
from backend.personal_api import serve
from backend.personal_finance import ALERT_DEFAULTS, FinanceError


class AlertPreferencesTests(unittest.TestCase):
    def test_silence_only_changes_display_and_is_isolated(self):
        with tempfile.TemporaryDirectory() as root:
            today = date.today().isoformat()
            def post(owner, action, **fields):
                return serve(root,owner,"POST",{},dict(action=action,**fields))
            def get(owner):
                return serve(root,owner,"GET",{"month":today[:7]}, {})
            post("one","plan",kind="subscription",name="Gym",id="gym-test",currency="CHF",
                 amount="30",date=today,frequency="once")
            before = get("one")
            self.assertIn("renewal", {a["kind"] for a in before["alerts"]})
            preferences = dict(ALERT_DEFAULTS,renewal=False)
            post("one","alert_preferences",preferences=preferences)
            after = get("one")
            self.assertNotIn("renewal", {a["kind"] for a in after["alerts"]})
            self.assertEqual(before["obligations"],after["obligations"])
            self.assertEqual(before["forecast"],after["forecast"])
            self.assertTrue(get("other")["alert_preferences"]["renewal"])
            with self.assertRaises(FinanceError):
                post("one","alert_preferences",preferences=dict(preferences,renewal="false"))
