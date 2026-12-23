"""Optional local SDK checks. Accept only a previously exported synthetic or approved experiment."""
import argparse
import json
from pathlib import Path


def check(form,prepared):
    p=prepared["payload"]
    if form=="qili":
        from engines.quantum.expansion_europe_ising import qili_schedule
        schedule=qili_schedule(p,total_time=10.,dt=.1)
        return dict(sdk="QiliSDK",qubits=schedule.nqubits,T=schedule.T,dt=schedule.dt)
    if form=="pulser":
        from pulser.devices import MockDevice
        from engines.quantum.expansion_europe_ruby import ruby_sequence
        seq=ruby_sequence(p,MockDevice)
        from pulser import Sequence
        restored=Sequence.from_abstract_repr(seq.to_abstract_repr())
        return dict(sdk="Pulser",device="MockDevice",duration_ns=restored.get_duration(),
                    atom_count=len(restored.register.qubit_ids))
    if form=="qibo":
        from qibo.backends import NumpyBackend
        from engines.quantum.expansion_europe_digital import qibo_circuit
        q=qibo_circuit(p,measure=False)
        obs=NumpyBackend().execute_circuit(q).probabilities()
        b=prepared["reference"]["probabilities"]
        err=max(abs(float(obs[int(format(i,"03b")[::-1],2)])-b[i]) for i in range(8))
        if err>1e-10:
            raise ValueError("El orden Qibo o el circuito no conserva las probabilidades")
        return dict(sdk="Qibo",statevector_max_error=err)
    from engines.quantum.expansion_europe_digital import compile_target
    if form=="aqt":
        from qiskit_aqt_provider import AQTProvider
        backend=AQTProvider().offline.ideal()
    elif form in ("star-fixture","garnet-fixture"):
        from iqm.qiskit_iqm.fake_backends import IQMFakeDeneb
        from iqm.qiskit_iqm.fake_backends.fake_garnet import IQMFakeGarnet
        backend=IQMFakeDeneb() if form=="star-fixture" else IQMFakeGarnet()
    else:
        raise ValueError("SDK de prueba no reconocido")
    compiled,stats=compile_target(p,backend)
    return dict(sdk=form,simulator=True,device=backend.name,**stats)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("sdk",choices=["aqt","qili","pulser","qibo","star-fixture","garnet-fixture"])
    parser.add_argument("experiment",type=Path)
    args=parser.parse_args()
    print(json.dumps(dict(hardware_executed=False,**check(args.sdk,json.loads(args.experiment.read_text(encoding="utf-8"))))))


if __name__=="__main__":
    main()
