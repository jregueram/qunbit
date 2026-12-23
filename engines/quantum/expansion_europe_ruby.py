"""Pulser register and three-segment Rydberg sweep for TGCC's Ruby adapter."""
import math
from itertools import combinations

from engines.quantum.expansion_europe_geometry import graph_case, induced_graph


def prepare_ruby(case):
    graph=graph_case(case)
    count=len(graph["labels"])
    # Do not export names or histories: only register positions and public integer node indices.
    p=dict(register_ids=[f"q{i}" for i in range(count)],positions_um=graph["positions_um"],
           edges=graph["edges"],interaction_radius_um=graph["interaction_radius_um"],
           min_distance_um=graph["min_distance_um"],channel="rydberg_global",
           lengths_ns=[1000,2000,1000],detuning_over_omega=[-1.5,1.5],
           shots=(case or {}).get("shots",128))
    if type(p["shots"]) is not int or not 1<=p["shots"]<=1000:
        raise ValueError("Disparos fuera del presupuesto de ensayo Ruby")
    if graph["closest_pair_um"]<5. or count>100:
        raise ValueError("El registro no cabe en el perfil público de Ruby Orion Beta")
    return dict(format="pasqal-pulser-rydberg-mis-v1",payload=p,hardware_executed=False,
                checks=dict(induced_edges_exact=True,closest_pair_um=graph["closest_pair_um"],
                            original_edges=len(graph["edges"]),physical_calibration_verified=False,
                            interaction_tails="C6/r^6 beyond the blockade radius remain; validate every measured set"),
                reference=dict(max_independent=graph["exact"],method="independent-set branch and bound"))


def ruby_sequence(payload,device,*,layout=None,physical=False):
    """Compile using a caller-supplied Pulser device from the entitled centre (or explicit local fixture)."""
    from pulser import Pulse, Register, Sequence, RampWaveform
    channel=device.channels.get("rydberg_global")
    if channel is None or channel.basis!="ground-rydberg":
        raise ValueError("La calibración no ofrece el canal Rydberg global")
    coords=payload["positions_um"]; ids=payload["register_ids"]; radius=payload["interaction_radius_um"]
    if physical and (layout is None or not device.is_calibrated_layout(layout)):
        raise ValueError("Falta un layout calibrado del centro Ruby")
    if layout is None:
        reg=Register(dict(zip(ids,coords,strict=True)))
    else:
        traps=layout.get_traps_from_coordinates(*coords)
        reg=layout.define_register(*traps,qubit_ids=ids)
    points=[list(reg.qubits[i]) for i in ids]
    if induced_graph(points,radius)!={tuple(v) for v in payload["edges"]}:
        raise ValueError("El registro calibrado induce un grafo distinto")
    omega=float(device.rabi_from_blockade(radius))
    d0,df=[x*omega for x in payload["detuning_over_omega"]]
    if not math.isfinite(omega) or omega<=0 or channel.max_amp is not None and omega>channel.max_amp:
        raise ValueError("El radio de bloqueo exige una amplitud que excede el canal")
    if channel.max_abs_detuning is not None and max(abs(d0),abs(df))>channel.max_abs_detuning:
        raise ValueError("Barrido fuera del rango de detuning")
    t0,t1,t2=payload["lengths_ns"]
    if any(d!=channel.validate_duration(d) for d in (t0,t1,t2)):
        raise ValueError("La secuencia necesita redondeo temporal por el dispositivo")
    seq=Sequence(reg,device)
    seq.declare_channel("global","rydberg_global")
    seq.add(Pulse.ConstantDetuning(RampWaveform(t0,0.,omega),d0,0.),"global")
    seq.add(Pulse.ConstantAmplitude(omega,RampWaveform(t1,d0,df),0.),"global")
    seq.add(Pulse.ConstantDetuning(RampWaveform(t2,omega,0.),df,0.),"global")
    seq.measure("ground-rydberg")
    return seq


def ruby_myqlm_job(sequence,shots):
    """Build the documented myQLM job only; entitlement and submission stay with TGCC."""
    from pulser_myqlm import IsingAQPU
    return IsingAQPU.convert_sequence_to_job(sequence,nbshots=shots,modulation=True)
