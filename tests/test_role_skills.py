"""The catalog is role-specific and the optional native operations remain read-only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from agents import role_grounding, role_skills, skill_actions


class RoleSkills(unittest.TestCase):
    def setUp(self):
        from tests.test_api import Access
        self.web = Access("test_learning_panel_access_and_empty_journals")
        self.web.setUp()
        self.addCleanup(self.web.doCleanups)
        directory = self.web.directory / "role-skills"
        directory.mkdir()
        for agent in role_skills.AGENTS:
            rows = [{"name": n, "eligible": True, "disabled": False, "blocked": False,
                     "missing": [], "source": "fixture"} for n in role_skills.GUIDES]
            if agent == "main":
                rows.append(dict(rows[0], name="diagnose-gateway"))
            rows += [dict(rows[0],name="weather"),dict(rows[0],name="github", eligible=False, missing=["bins: gh"])]
            (directory / (agent+".json")).write_text(json.dumps({"checked_at":time.time(),"skills":rows}),encoding="utf-8")
        mark = patch.object(role_skills, "_document", return_value="a"*64)
        mark.start()
        self.addCleanup(mark.stop)

    def post(self, **body):
        return self.web.post(self.web.pc, "/api/qwen", body)

    def test_catalog_and_permissions(self):
        self.assertEqual(self.post(action="installed_skills").status_code,401)
        self.web.register()
        catalog = self.post(action="installed_skills").json
        self.assertEqual(catalog["counts"],dict(integrated=7,on_demand=1,inventory_only=1,ineligible=1))
        for role in range(1,41):
            self.assertTrue(role_skills.guidance(self.web.directory,role)["instructions"])
        for value in (None,True,0,41,"../13"):
            self.assertEqual(self.post(action="role_skills",role=value).status_code,400)
        self.assertEqual(self.post(action="run_role_skill",role=6,skill="diagnose-gateway").status_code,400)
        self.assertEqual(self.post(action="run_role_skill",role=13,skill="diagnose-gateway",cmd="bad").status_code,400)
        self.assertEqual(self.post(action="run_role_skill",role=13,skill="weather").status_code,400)

    def test_explicit_native_receipt_is_owner_scoped_and_idempotent(self):
        self.web.register()
        spec=dict(role=13,skill="diagnose-gateway")
        with patch.object(skill_actions,"_invoke",return_value={"valid":True}) as native:
            initial=self.post(action="run_role_skill",**spec).json
            self.assertEqual(initial["state"],"running")
            end=time.monotonic()+3
            while time.monotonic()<end:
                receipt=self.post(action="role_skill_receipt",**spec).json
                if receipt["state"]!="running":
                    break
                time.sleep(.02)
            self.assertEqual(receipt["state"],"completed")
            self.assertTrue(receipt["receipt"]["result"]["valid"])
            self.assertEqual(self.post(action="run_role_skill",**spec).json,receipt)
            self.assertEqual(skill_actions.latest(self.web.directory,"another owner",13,"diagnose-gateway")["state"],"never")
            native.assert_called_once_with("diagnose-gateway")

    def test_free_text_finance_grounding(self):
        fact={"source":"Libro paper", "summary":"Costes de la ventana", "metrics":{"jobs":0,"paper_fees_chf":.84}}
        check=lambda text:role_grounding.check(38,fact,text)["state"]
        self.assertEqual(check("El coste de ejecución es cero porque no hay trabajos"),"contradicted")
        self.assertEqual(check("El coste de ejecución no es cero"),"unverified")
        self.assertEqual(check("El coste de ejecución es 0.84 CHF"),"unverified")
        self.assertEqual(check(fact["summary"]),"supported")
        self.assertEqual(role_grounding.check(5,{"source":"BCE","metrics":{"headlines":10}},
                         "Falta la fuente específica de la cobertura")["state"],"unverified")
        self.assertEqual(role_grounding.check(32,{"metrics":{"version":9}},
                         "La discrepancia de la versión 9")["state"],"unverified")
