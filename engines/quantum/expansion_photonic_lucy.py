"""Offline Perceval handoff for the TGCC allocation and optical cross-checks."""
import hashlib
from importlib.metadata import version

from .expansion_photonic_problems import photonic
from .quandela_photonic import build_photonic_circuit, load_experiment


def bundle(case=None):
    import numpy as np
    from perceval import BasicState
    from perceval.serialization import serialize
    response=photonic(case,{"max_photons":12,"max_modes":24})
    payload=response["payload"]
    circuit=build_photonic_circuit(payload["spec"])
    modes=circuit.m
    encoded=serialize(circuit,compress=False)
    fock=serialize(BasicState([1]+[0]*(modes-1)),compress=False)
    def digest(value):return hashlib.sha256(value.encode()).hexdigest()
    out={"schema":"qunbit-perceval-v1","perceval_version":version("perceval-quandela"),"target_centre":"CEA-TGCC",
         "machine":"Lucy","logical_modes":modes,"physical_modes":modes,"requested_shots":payload["shots"],
         "mode_to_state":[format(k,"0"+str(modes.bit_length()-1)+"b") for k in range(modes)],
         "circuit":encoded,"input_state":fock,"circuit_sha256":digest(encoded),"input_state_sha256":digest(fock),
         "reference_probabilities":response["reference"]["probabilities"],"hardware_executed":False}
    restored,_=load_experiment(out)
    actual=np.abs(np.asarray(restored.compute_unitary())[:,0])**2
    error=float(max(abs(actual-np.asarray(out["reference_probabilities"]))))
    if error>1e-10:raise ValueError("La codificación fotónica no se conserva en el intercambio.")
    out["max_probability_error"]=error
    return out
