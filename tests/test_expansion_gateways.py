import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from engines.quantum import expansion_gateways as g
from engines.quantum import expansion_gateways_packages as packets
from engines.quantum import expansion_gateways_transport as transport
from engines.quantum.expansion_gateways_programs import aquila_measurements, canonical_counts
from engines.quantum import expansion_dispatch as scheduler


class GatewayTests(unittest.TestCase):
    def test_catalogues_have_real_reference_and_no_default_grant(self):
        with TemporaryDirectory() as tmp:
            for slug in g.ROUTES:
                p=g.prepare(slug)
                self.assertFalse(p["hardware_executed"],slug)
                self.assertTrue(p["reference"] and p["checks"] and p["payload"],slug)
                self.assertFalse(g.admission(slug,p,tmp,time.time())["authorized"],slug)
                json.dumps(p,allow_nan=False)
        self.assertEqual(g.ROUTES["aquila-bloqade"]["pool"],g.ROUTES["aquila-braket"]["pool"])
        self.assertEqual(g.ROUTES["aquila-bloqade"]["physical_id"],g.ROUTES["aquila-braket"]["physical_id"])
        self.assertNotEqual(g.ROUTES["quafu-sqc"]["pool"],g.ROUTES["quafu-classic-baihua"]["pool"])
        self.assertNotEqual(g.ROUTES["forte-braket"]["physical_id"],"QuantumBasel")

    def test_local_cqasm_rotation_quantization_and_measurements(self):
        p=g.prepare("tuna-17");self.assertIn("version 3.0",p["payload"]["program"])
        self.assertEqual(p["payload"]["program"].count("= measure"),3)
        self.assertGreater(p["checks"]["total_variation_after_quantization"],0)
        self.assertAlmostEqual(sum(p["checks"]["quantized_distribution"]),1)
        self.assertEqual(canonical_counts({"100":2,"001":1},3,bit_order=[0,1,2]),{"001":2,"100":1})
        with self.assertRaises(ValueError):canonical_counts({"3":2},2,bit_order=[2,1,0])

    def test_aquila_independent_set_filter_and_hardware_limits(self):
        p=g.prepare("aquila-braket");self.assertEqual(p["reference"]["maximum_independent_set"]["size"],3)
        def shot(pre,post):return {"shotMetadata":{"shotStatus":"Success"},"shotResult":{"preSequence":pre,"postSequence":post}}
        r=aquila_measurements({"measurements":[shot([1]*6,[0,1,0,1,0,1]),shot([0]*6,[1]*6)]},p,2)
        self.assertEqual((r["accepted"],r["discarded"],r["score"]["feasible"]),(1,1,1))
        with self.assertRaises(ValueError):
            g.prepare("aquila-braket",{"graph":{"labels":["a","b"],"edges":[],"positions_um":[[0,0],[90,0]]}})
        with self.assertRaises(ValueError):
            g.prepare("aquila-braket",{"graph":{"labels":["a","b"],"edges":[[0,1]],"positions_um":[[0,0],[5,1]]}})

    def test_centre_pack_is_bound_and_application_is_local(self):
        with TemporaryDirectory() as d:
            f=Path(d)/"draft.zip";p=g.prepare("origin-incentives")
            m=packets.export_package("origin-incentives",p,f)
            self.assertFalse(p["payload"]["draft"]["submitted"]);self.assertFalse(m["physical_execution"])
            self.assertEqual(packets.read_package(f)[1],p["payload"])
            with self.assertRaises(FileExistsError):packets.export_package("origin-incentives",p,f)
            with self.assertRaises(ValueError):packets.validate_centre_receipt(f,{},physical_id="x",allocation="a",known_at=10)

    def test_compiler_is_bound_to_real_selected_backend(self):
        p=g.prepare("tuna-17");device=SimpleNamespace(id=12,nqubits=17,is_hardware=True,enabled=True,
                                                      name="Tuna-17",max_number_of_shots=2048)
        api=SimpleNamespace(get_backend_type=lambda i:device,
                            compile_file=lambda file_path,backend_type_id:file_path.read_text("utf-8").splitlines()[0])
        self.assertEqual(transport.compile_quantum_inspire("tuna-17",p,12,api),"version 3.0")
        device.is_hardware=False
        with self.assertRaises(ValueError):transport.compile_quantum_inspire("tuna-17",p,12,api)

    def test_different_gateways_discover_without_promoting_emulators(self):
        sp=SimpleNamespace(list_devices=lambda:[SimpleNamespace(code="digital-a",name="sim",type="digitalSimulator",status="online",nqubits=4)])
        self.assertEqual(g.discover("speqtrum",sp)[0]["type"],"digitalSimulator")
        qc=SimpleNamespace(backends=lambda:{"Wukong":False})
        self.assertFalse(g.discover("origin-wukong-180",qc)[0]["available"])
        self.assertEqual(g.discover("quafu-classic-baihua",lambda:{"data":[{"system_name":"Baihua","status":"Offline"},{"system_name":"ScQ-P5","status":"Online"}]})[0]["status"],"Offline")

    def grant(self,d,route,p):
        root=Path(d)/"quantum-access";root.mkdir(exist_ok=True)
        (root/"published.txt").write_bytes(b"isolated test award; not a real entitlement")
        written=root/"written.txt";written.write_bytes(b"isolated written commercial agreement for this test account and project")
        row=g.ROUTES[route];now=time.time();doc=dict(route=route,pool=row["pool"],unit=row["unit"],
            commercial_evidence_file=written.name,commercial_evidence_sha256=hashlib.sha256(written.read_bytes()).hexdigest(),
            evidence_file="published.txt",evidence_sha256=hashlib.sha256((root/"published.txt").read_bytes()).hexdigest(),
            authorized=True,disclosure_permitted=True,rights_research=True,owner_confirmed=True,
            physical_identity_confirmed=True,capabilities_verified=True,purpose="noncommercial_research",written_commercial_permission=True,retain_measurements=True,retention_until=now+3600,
            compiled_program_sha256=p["program_sha256"],quantization_error_accepted=True,
            expires=now+1000,remaining=4096,units=1024,physical_id=row["physical_id"],readout_order=[2,1,0],
            account="isolated-account",allocation_id="isolated-award",provider_target="17",
            quote=dict(program_sha256=p["program_sha256"],shots=p["shots"],maximum_payable=0,currency="CHF",provider_debit_units=1024,
                       covers_task=True,covers_shots=True,covers_auxiliaries=True,hard_cap_without_overage=True,
                       queue_window_verified=True,expires=now+300))
        path=root/(route+".json");path.write_text(json.dumps(doc));return doc,path

    def test_zero_budget_all_cost_and_rights(self):
        with TemporaryDirectory() as d:
            route="tuna-17";p=g.prepare(route);doc,path=self.grant(d,route,p)
            self.assertTrue(g.admission(route,p,d,time.time())["authorized"])
            doc["purpose"]="commercial";doc["written_commercial_permission"]=False;path.write_text(json.dumps(doc))
            self.assertFalse(g.admission(route,p,d,time.time())["authorized"])
            doc["written_commercial_permission"]=True;doc["quote"]["covers_auxiliaries"]=False;path.write_text(json.dumps(doc))
            self.assertFalse(g.admission(route,p,d,time.time())["authorized"])
            doc["quote"]["covers_auxiliaries"]=True;doc["quote"]["maximum_payable"]=.0001;path.write_text(json.dumps(doc))
            self.assertFalse(g.admission(route,p,d,time.time())["authorized"])

    def test_real_planner_roundtrip_uses_persisted_id_and_readout_after_restart(self):
        with TemporaryDirectory() as d:
            route="tuna-17";p=g.prepare(route);doc,path=self.grant(d,route,p)
            now=time.time()
            counts={"101":1024}
            with patch.object(transport,"submit",return_value="76-qa") as send,patch.object(transport,"retrieve",
                    return_value={"status":"completed","remote_id":"76-qa","device":doc["physical_id"],"counts":counts}):
                out=scheduler.dispatch(d,route,None,experiment="anonymous-test",deadline=now+120,adapter=g)
                self.assertEqual(out["remote_id"],"76-qa");path.unlink()
                again=scheduler.dispatch(d,route,None,experiment="anonymous-test",deadline=now+120,adapter=g)
                self.assertEqual(again["id"],out["id"]);self.assertEqual(send.call_count,1)
                self.assertEqual(scheduler.poll(d,out["id"],adapter=g)["state"],"completed")

    def test_commercial_right_is_written_and_revocation_excludes_measurements(self):
        with TemporaryDirectory() as d:
            route="tuna-17";p=g.prepare(route,{"intended_use":"paper_app"})
            doc,path=self.grant(d,route,p)
            (path.parent/doc["commercial_evidence_file"]).write_bytes(b"unmatched")
            self.assertFalse(g.admission(route,p,d,time.time())["authorized"])
            r=g.prepare(route,{"intended_use":"research_only"})
            self.assertTrue(g.admission(route,r,d,time.time())["authorized"])
            with patch.object(transport,"submit",return_value="qa-id"),patch.object(transport,"retrieve") as pull:
                job=scheduler.dispatch(d,route,{"intended_use":"research_only"},experiment="revoc",deadline=time.time()+60,adapter=g)
                (path.parent/("revoke-"+g.data_hash(doc["allocation_id"])+".json")).write_text("{}")
                self.assertFalse(g.admission(route,r,d,time.time())["authorized"])
                state=scheduler.poll(d,job["id"],adapter=g)
                self.assertNotEqual(state["state"],"completed")
                pull.assert_not_called()
