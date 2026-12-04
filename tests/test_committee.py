import unittest

from agents.committee import assess, without_stale_hardware


NOW = 1800000000


def reviews():
    metrics = {
        12: {"reconciled": True},
        13: {"veto": False},
        27: {"mode": "paper", "issues": []},
        28: {"quick_check": "ok", "disk_free_gib": 1.0},
        1: {"signals": {"ETH": "sell"}},
        8: {"spreads_bps": {"ETH": 40}},
        11: {"weights": {"ETH": 0.05}, "equity_chf": 10000},
    }
    return {i: dict(status="funcional", at=NOW, metrics=m) for i, m in metrics.items()}


class Committee(unittest.TestCase):
    def test_scoped_evidence_weight_and_veto(self):
        rows = reviews()
        cut = assess(rows, "ETH", "buy", now=NOW)
        self.assertEqual(len(cut["contributors"]), 40)
        self.assertFalse(cut["veto"])
        self.assertLess(cut["factor"], 1)
        self.assertGreater(
            assess(rows, "ETH", "sell", now=NOW)["factor"], cut["factor"]
        )
        other = assess(
            rows, "gate:DOGE_USDT", "buy", base="DOGE", venue="gate", now=NOW
        )
        self.assertGreater(other["factor"], cut["factor"])
        self.assertFalse(other["contributors"][0]["applied"])
        rows[12]["metrics"]["reconciled"] = False
        self.assertTrue(assess(rows, "ETH", "buy", now=NOW)["veto"])

    def test_outdated_or_missing_controls(self):
        rows = reviews()
        self.assertEqual(assess(rows, "USD", "buy", now=NOW + 121)["factor"], 0)
        rows.pop(13)
        self.assertEqual(assess(rows, "USD", "buy", now=NOW)["factor"], 0)

    def test_physical_zero_asset_scoped(self):
        rows = reviews()
        rows[7] = dict(
            status="funcional",
            at=NOW,
            metrics={
                "allocation": {
                    "assets": {
                        "ETH": {
                            "physical_expires_at": NOW + 1,
                            "physical_target_pct": 0,
                        }
                    }
                }
            },
        )
        self.assertTrue(assess(rows, "ETH", "buy", now=NOW)["veto"])
        self.assertFalse(assess(rows, "ETH", "sell", now=NOW)["veto"])

    def test_expired_zero_removed_without_overriding_risk(self):
        rows = reviews()
        rows[7] = dict(
            status="funcional",
            at=NOW,
            metrics={
                "allocation": {
                    "assets": {
                        "ETH": {
                            "physical_expires_at": NOW + 1,
                            "physical_target_pct": 0,
                        }
                    }
                }
            },
        )
        original = assess(rows, "ETH", "buy", now=NOW)
        self.assertTrue(original["veto"])
        cleared = without_stale_hardware(original)
        self.assertFalse(cleared["veto"])
        self.assertGreater(cleared["factor"], 0)
        self.assertTrue(original["contributors"][6]["applied"])
        rows[13]["metrics"]["veto"] = True
        self.assertTrue(
            without_stale_hardware(assess(rows, "ETH", "buy", now=NOW))["veto"]
        )
