"""Prepared photonic, annealing and specialist resources for the shared research scheduler."""

import time

from . import expansion_photonic_grants as grants
from . import expansion_photonic_problems as problems
from . import expansion_photonic_transport as transport


def route(name, priority, provider, gateway, machine, pool, unit, access, blocker, activation, source, entrypoint):
    return dict(name=name, priority=priority, provider=provider, gateway=gateway, machine=machine,
                pool=pool, unit=unit, access=access, rights="Sólo investigación autorizada; validar la concesión y la divulgación antes de enviar.",
                blocker=blocker, activation=activation, source=source, entrypoint=entrypoint)


QUANDELA = "https://www.quandela.com/products-and-services/cloud/"
DWAVE = "https://www.dwavequantum.com/quantum-launchpad/"
NEXUS = "https://docs.quantinuum.com/systems/"
ROUTES = {
    "quandela-ascella": route("Ascella",1,"Quandela","Quandela Cloud","qpu:ascella","quandela-explorer","seconds","Explorer","Verificar cuota mensual compartida antes de cada envío.","Cuenta cifrada del HP y reserva conjunta con Bélénos.",QUANDELA,"Perceval / RPCHandler"),
    "quandela-belenos": route("Bélénos",0,"Quandela","Quandela Cloud","qpu:belenos","quandela-explorer","seconds","Explorer","Cuota común y estado de calibración en tiempo real.","Mantener el observador Bélénos y reservar el expediente habitual.",QUANDELA,"Perceval / RPCHandler"),
    "quandela-lucy": route("Lucy",8,"Quandela / CEA-TGCC","EuroHPC / GENCI","Lucy","eurohpc-lucy","allocation_seconds","Por concesión","Falta asignación de centro y transporte oficial autenticado.","Importar la concesión, cuenta TGCC y su canal de intercambio.","https://www.quandela.com/wp-content/themes/quandela/assets/documents/Lucy_Starter_pack.pdf","Perceval / paquete portable para TGCC"),
    "dwave-advantage2": route("Advantage2",2,"D-Wave","Leap / LaunchPad","Advantage2","dwave-leap-project","solver_seconds","LaunchPad por aprobación","No consta proyecto con token y límite gratuito efectivo.","Obtener concesión y conectar el proyecto y solver físicos elegibles.",DWAVE,"Ocean / DWaveSampler"),
    "dwave-leap-hybrid": route("Leap Hybrid BQM",0,"D-Wave","Leap / LaunchPad","hybrid_binary_quadratic_model","dwave-leap-project","solver_seconds","Acceso por proyecto","Falta asignación de solver híbrido y garantía de coste.","Conectar solver híbrido asignado y comprobar mínimo de tiempo.",DWAVE,"Ocean / LeapHybridSampler"),
    "qci-dirac3": route("Dirac-3",12,"QCi","QCi Cloud","dirac-3","qci-dirac","seconds","Prueba inicial anunciada de diez minutos","Sin token ni protección contra uso con saldo negativo.","Obtener concesión con techo efectivo de gasto y disponibilidad de Dirac-3.","https://quantumcomputinginc.com/technology/quantum-computing","qci-client / sample-hamiltonian"),
    "quantinuum-helios": route("Helios",14,"Quantinuum","Nexus","Helios-1","quantinuum-hardware","HQC","Startup Partner / asignación","No consta proyecto Nexus con HQC gratuitos.","Conectar concesión hardware con max_cost y derechos documentados.",NEXUS,"Guppy / HUGR / qnexus"),
    "quantinuum-h2": route("Quantinuum H2",0,"Quantinuum","Nexus","H2-1","quantinuum-hardware","HQC","Según concesión","Falta asignación H2 específica.","Consultar máquina H2 disponible en el proyecto Nexus.",NEXUS,"pytket / qnexus"),
    "quantinuum-helios-emulator": route("Helios-1E",0,"Quantinuum","Nexus","Helios-1E","quantinuum-emulator","emulator_credits","Por proyecto","No consta asignación de emulación.","Comprobar cuota del emulador independientemente de la física.",NEXUS,"Guppy / HUGR / qnexus"),
    "alicebob-boson4": route("Boson 4",18,"Alice & Bob","Felis / Google Cloud Marketplace","Boson 4 A/B/C","felis-hardware-month","seconds","Una hora/mes anunciada; después 5.000 USD/h","Falta suscripción autorizada con límite efectivo cero y clave Felis.","Verificar techo económico y elegir un único QPU:1Q:BOSON_4[A-C] activo.","https://felis.alice-bob.com/docs/felis_cloud/about_felis_cloud/","Felis / Qiskit AliceBobRemoteProvider"),
}
ROUTES["quandela-ascella"]["capabilities"] = {"max_photons":6,"max_modes":12}
ROUTES["quandela-belenos"]["capabilities"] = {"max_photons":12,"max_modes":24}
ROUTES["quandela-lucy"]["capabilities"] = {"max_photons":12,"max_modes":24}
ROUTES["alicebob-boson4"]["capabilities"] = {"exposed_qubits":1,"variants":["4A","4B","4C"]}
for _route in ("quandela-ascella","quandela-belenos"):
    ROUTES[_route]["market_spec_sizes"] = [8]
    ROUTES[_route]["market_weekly_only"] = True
    ROUTES[_route]["capabilities"]["market_spec_sizes"] = [8]



def prepare(route, case=None):
    meta = ROUTES[route]
    if route.startswith("quandela-"):
        return problems.photonic(case, meta["capabilities"])
    if route.startswith("dwave-"):
        return problems.select_three(case)
    if route == "qci-dirac3":
        return problems.weights(case)
    if route.startswith("quantinuum-"):
        return problems.gate_reference(case, helios=route != "quantinuum-h2")
    return problems.cat_calibration(case)


def admission(route, prepared, directory, now):
    meta = ROUTES[route]
    if route in ("quandela-ascella","quandela-belenos"):
        if prepared != prepare(route, None) and not transport.weekly_disclosure(directory,meta,prepared,now):
            return {"authorized":False,"reason":"Esta asignación sólo permite la demostración pública fija."}
        return transport.explorer_admission(meta,directory,now)
    if route=="quandela-lucy":
        return {"authorized":False,"reason":meta["blocker"]}
    return grants.admission(route,meta,prepared,directory,now)


def submit(route, prepared, reservation):
    meta = ROUTES[route]
    if route=="quandela-lucy":
        raise PermissionError(meta["blocker"])
    if route not in ("quandela-ascella","quandela-belenos"):
        return grants.submit(route,meta,prepared,reservation)
    if prepared != prepare(route, None) and not transport.weekly_disclosure(
            reservation["directory"], meta, prepared, time.time()):
        raise PermissionError("El expediente Explorer sólo admite coeficientes sintéticos públicos.")
    return transport.photonic_submit(route, meta, prepared, reservation)


def retrieve(route, remote_id, reservation):
    if route in ("quandela-ascella","quandela-belenos"):
        return transport.photonic_retrieve(ROUTES[route],remote_id,reservation)
    if route=="quandela-lucy":
        raise PermissionError(ROUTES[route]["blocker"])
    return grants.retrieve(route,remote_id,reservation)


def reconcile(route, idempotency_key, reservation):
    if route in ("quandela-ascella","quandela-belenos"):
        return transport.photonic_reconcile(ROUTES[route],idempotency_key,reservation)
    return grants.reconcile(route,idempotency_key,reservation) if route!="quandela-lucy" else None
