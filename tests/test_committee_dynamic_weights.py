import unittest

from agents.committee import assess, without_stale_hardware
from tests.test_committee import NOW,reviews


class DynamicCommittee(unittest.TestCase):
    def test_exact_conservation_stability_and_input_provenance(self):
        rows=reviews()
        metrics=rows[1]["metrics"]
        rows[1].update(source="Kraken",data_at=NOW)
        rows[8].update(source="Kraken",data_at=NOW)
        result=assess(rows,"ETH","buy",now=NOW)
        self.assertEqual(len(result["contributors"]),40)
        by_id={r["id"]:r for r in result["contributors"]}
        self.assertEqual(sum(r["weight_bps"] for r in by_id.values()),10000)
        self.assertEqual(by_id[8]["weight_bps"],by_id[1]["weight_bps"])
        self.assertEqual(result["factor"],round(1-sum(r["weight_bps"]*r["effect"] for r in by_id.values())/10000,6))
        rows[8].update(data_at=NOW-90)
        older=assess(rows,"ETH","buy",now=NOW)["contributors"]
        self.assertLess(older[7]["weight_bps"],older[0]["weight_bps"])
        rows[1].update(quality="Última actualización fallida: fuente",source="")
        failed=assess(rows,"ETH","buy",now=NOW)["contributors"]
        self.assertLess(failed[0]["quality"],by_id[1]["quality"])
        self.assertEqual(metrics,rows[1]["metrics"])
        self.assertEqual(assess(dict(reversed(list(rows.items()))),"ETH","buy",now=NOW)["contributors"],failed)

    def test_no_fabricated_weight_when_empty_and_veto_has_authority(self):
        result=assess({},"ETH","buy",now=NOW)
        self.assertTrue(result["veto"])
        self.assertEqual(result["weight_total_bps"],0)
        self.assertEqual(result["unallocated_bps"],10000)
        self.assertEqual(len(result["contributors"]),40)
        rows=reviews()
        rows[1].update(source="Kraken",data_at=NOW+1,evaluated_at=NOW+1,kind="diagnóstico")
        rows[27].update(source="Verificación",data_at=NOW+1,evaluated_at=NOW+1,kind="diagnóstico")
        result=assess(rows,"ETH","buy",now=NOW)
        self.assertFalse(result["veto"])
        self.assertFalse(result["contributors"][0]["applied"])
        self.assertGreater(result["contributors"][26]["weight_bps"],0)
        rows[27]["evaluated_at"]=NOW-1
        self.assertTrue(assess(rows,"ETH","buy",now=NOW)["veto"])
        rows[27].update(evaluated_at=NOW+1,metrics={"mode":"live","issues":[]})
        self.assertTrue(assess(rows,"ETH","buy",now=NOW)["veto"])
        self.assertTrue(assess(rows,"ETH","buy",now=NOW+121)["veto"])

    def test_withdraw_qpu_recalculates_but_risk_veto_survives(self):
        rows=reviews()
        rows[7]=dict(status="funcional",at=NOW,source="physical",data_at=NOW,
                     metrics={"allocation":{"assets":{"ETH":{"physical_expires_at":NOW+1,"physical_target_pct":0}}}})
        rows[13]["metrics"]["veto"]=True
        decision=assess(rows,"ETH","buy",now=NOW)
        without=without_stale_hardware(decision)
        self.assertTrue(without["veto"])
        self.assertEqual(without["weight_total_bps"],10000)
        self.assertEqual(without["contributors"][6]["weight_bps"],0)
        self.assertGreater(decision["contributors"][6]["weight_bps"],0)
