import hashlib
import inspect
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from zipfile import ZipFile

from engines.quantum import expansion_europe as eu
from engines.quantum.expansion_europe_centre import canonical,centre_package,import_centre_receipt,sha,verify_package
from engines.quantum.expansion_europe_digital import canonical_counts,compile_bsc_snapshot,discover_backend
from engines.quantum.expansion_europe_geometry import graph_case,graph_from_history,score_counts
from engines.quantum.expansion_europe_ising import calibrated_map
from engines.quantum.expansion_europe_qmio import run,recover


class EuropeanQPU(unittest.TestCase):
    def test_nine_real_routes_package_deterministic_without_external_calls(self):
        self.assertEqual({v["priority"] for v in eu.ROUTES.values()},{3,4,5,6,7,9,10,11,16})
        for route in eu.ROUTES:
            with self.subTest(route=route):
                raw=centre_package(route); self.assertEqual(raw,centre_package(route))
                self.assertFalse(verify_package(raw)["hardware_executed"])
                with ZipFile(io.BytesIO(raw)) as package:
                    for n in package.namelist():
                        if n.endswith(".py"):
                            compile(package.read(n),n,"exec")

    def test_qgreen_is_the_same_dwave_problem_with_all_states_certified(self):
        from engines.quantum.expansion_photonic_problems import select_three
        d=select_three(None); q=eu.prepare("qgreen-bsc")
        self.assertEqual(q["case_sha256"],d["payload"]["case_sha256"])
        self.assertEqual(q["reference"]["feasible_portfolios"],56)
        self.assertEqual(q["checks"]["states_checked"],256)
        self.assertAlmostEqual(q["reference"]["optimum"],d["reference"]["optimum"])
        self.assertLess(q["checks"]["max_energy_residual"],1e-9)
        self.assertTrue(all(x.bit_count()==3 for x in q["reference"]["optimal_masks"]))
        self.assertEqual(sorted(sum(1<<i for i in v) for v in d["reference"]["solutions"]),q["reference"]["optimal_masks"])

    def test_calibration_rejects_missing_couplers_stale_precision_and_wrong_chip(self):
        p=eu.prepare("qgreen-bsc")["payload"]
        c=dict(machine="QGreen",id="test-only",observed=1,expires=10,logical_to_physical=list(range(8)),
               active_qubits=list(range(8)),couplers=[[a,b] for a,b,_ in p["J"]],
               h_range=[-1,1],j_range=[-1,1],h_step=0,j_step=0)
        self.assertEqual(calibrated_map(p,c,3)["chain_length"],1)
        for bad in [dict(c,couplers=c["couplers"][:-1]),dict(c,h_step=1),dict(c,expires=2),dict(c,machine="QBlue")]:
            with self.assertRaises(ValueError):calibrated_map(p,bad,3)

    def test_ruby_rejects_extra_edges_and_counts_validity_on_original_graph(self):
        p=graph_case();self.assertEqual(p["exact"]["size"],3)
        with self.assertRaises(ValueError):graph_case(dict(p,edges=p["edges"][:-1]))
        d=score_counts({"101010":3,"110000":2},p["labels"],p["edges"],expected_shots=5)
        self.assertEqual((d["feasible"],d["infeasible"]),(3,2))
        for bad in ({"101010":True},{"111111":0},{"11":4}):
            with self.assertRaises(ValueError):score_counts(bad,p["labels"],p["edges"])

    def test_dated_graph_uses_only_information_known_at_cutoff(self):
        base={s:[[j,j,v*j] for j in range(12)] for s,v in (("s0",1),("s1",2),("s2",-1))}
        prior=graph_from_history(base,12)
        self.assertEqual(prior["edges"],[[0,1]])
        for s in base:base[s].append([11.5,14,12345])
        self.assertEqual(prior,graph_from_history(base,12))

    def test_digital_order_and_input_ref(self):
        a=eu.prepare("qblue-bsc");b=eu.prepare("qred-bsc")
        self.assertEqual(a["payload"]["qasm_sha256"],b["payload"]["qasm_sha256"])
        self.assertLess(a["checks"]["cpu_ideal_residual"],1e-10)
        self.assertEqual(canonical_counts({"100":7},[0,1,2],7),{"001":7})
        with self.assertRaises(ValueError):canonical_counts({"111":3},[0,1,1],3)
        with self.assertRaises(ValueError):eu.prepare("piast-aqt",dict(spec={"energies":[0]*8,"beta":.2,"gamma":.5},shots=201))

    def test_separate_snapshots_change_physical_mapping(self):
        c=dict(machine="QBlue",id="blue-example",observed=10,expires=100,active_qubits=[4,7,9],
               couplers=[[4,7],[7,4],[7,9],[9,7]],basis_gates=["rz","sx","x","cx"])
        source=eu.prepare("qblue-bsc")
        _,blue=compile_bsc_snapshot(source,c,20)
        with self.assertRaises(ValueError):compile_bsc_snapshot(eu.prepare("qred-bsc"),c,20)
        red=dict(c,machine="QRed",id="red-example",active_qubits=[6,12,22],
                 couplers=[[6,12],[12,6],[6,22],[22,6],[12,22],[22,12]])
        _,mapped=compile_bsc_snapshot(eu.prepare("qred-bsc"),red,20)
        self.assertEqual(set(blue["readout_to_physical"].values()),{4,7,9})
        self.assertEqual(set(mapped["readout_to_physical"].values()),{6,12,22})
        self.assertGreaterEqual(blue["two_qubit"],mapped["two_qubit"])

    def test_backend_selection_requires_exact_resource_for_basq_and_qmio(self):
        fake=Mock();grant=dict(resource="qmio-simulator",physical_id="fake",allocation_id="x")
        with self.assertRaises(ValueError):discover_backend("qmio-cesga",grant,service=fake)
        with self.assertRaises(ValueError):discover_backend("basq-ibm",grant,service=fake)
        discover_backend("basq-ibm",dict(grant,instance="basq-test",resource="ibm_basquecountry"),service=fake)
        fake.backend.assert_called_once_with("ibm_basquecountry",instance="basq-test")

    def test_independent_centre_receipt_requires_bound_lease_machine_and_sentinels(self):
        p=eu.prepare("qmio-cesga",dict(spec={"energies":[0]*8,"beta":.2,"gamma":.5},shots=64))
        ticket=dict(route=p["route"],allocation_id="grant",physical_id="chip-a",remote_id="r",reservation_id="key",
                    experiment_sha256=sha(canonical(p)),shots_requested=64,deadline=20,received=21)
        fields={k:v for k,v in ticket.items() if k not in {"received","deadline","shots_requested"}}
        body=dict(fields,machine="Qmio",mode="physical",submitted=10,completed=19,shots_returned=63,
                  counts={"001":63},printed_logical_bits=[2,1,0],calibration_id="c",partition="qpu",slurm_job_id="20",
                  basis_patterns={"0":{"001":63},"1":{"010":63},"2":{"100":63}})
        def verify(data,sig):return sig==hashlib.sha256(b"test-signer"+data).hexdigest()
        def signed(b):return dict(body=b,signature=hashlib.sha256(b"test-signer"+canonical(b)).hexdigest())
        rec=import_centre_receipt(p,signed(body),ticket=ticket,verify=verify)
        self.assertFalse(rec["timely"]);self.assertTrue(rec["hardware_executed"])
        self.assertIsNone(rec["actual_additional_cost"]);self.assertFalse(rec["zero_actual_cost_confirmed"])
        zero=dict(CHF=0,EUR=0,USD=0)
        self.assertTrue(import_centre_receipt(p,signed(dict(body,actual_additional_cost=zero)),ticket=ticket,verify=verify)["zero_actual_cost_confirmed"])
        for changed in (dict(mode="simulator"),dict(physical_id="other"),dict(partition="qlm"),
                        dict(printed_logical_bits=[0,1,2]),dict(shots_returned=65),dict(started=20),
                        dict(actual_additional_cost={"CHF":False,"EUR":0,"USD":0})):
            with self.assertRaises(ValueError):import_centre_receipt(p,signed(dict(body,**changed)),ticket=ticket,verify=verify)
        with self.assertRaises(ValueError):import_centre_receipt(p,signed(body),ticket=ticket,verify=lambda *a:False)

    def test_qmio_signing_prevents_unsigned_send_and_ambiguous_retry(self):
        e=eu.prepare("qmio-cesga")
        qasm="OPENQASM 3.0;\n"
        key="a"*32
        t=dict(authorized=True,zero_cost_ceiling=True,disclosure_permitted=True,rights_research=True,
               max_additional_cost={"CHF":0,"EUR":0,"USD":0},reservation_id=key,mode="physical",route=e["route"],
               physical_id="test-chip",allocation_id="test-grant",calibration_id="test-cal",expires=150,
               pool="cesga-qmio-award",unit="QPU hours",units=.01,remaining=.02,
               compiled_sha256=sha(qasm.encode()),experiment_sha256=sha(canonical(e)),shots=e["payload"]["shots"])
        attempts=[]
        def lost():
            attempts.append(1)
            raise TimeoutError("test-only interrupted dispatch")
        with tempfile.TemporaryDirectory() as d:
            params=dict(shared_directory=Path(d),slurm_job_id="77",partition="qpu",compiled_qasm=qasm,now=120,
                        service_factory=lost)
            ticket=dict(body=t,signature="fixture")
            with self.assertRaises(ValueError):run(e,ticket,verify=lambda *_:False,**params)
            for change in (dict(units=.03),dict(unit="shots"),dict(remaining=True)):
                with self.assertRaises(ValueError):run(e,dict(ticket,body=dict(t,**change)),verify=lambda *_:True,**params)
            self.assertEqual(recover(Path(d),key)["state"],"unknown")
            with self.assertRaises(TimeoutError):run(e,ticket,verify=lambda *_:True,**params)
            self.assertEqual(run(e,ticket,verify=lambda *_:True,**params)["state"],"dispatch_uncertain")
            self.assertEqual(attempts,[1])
