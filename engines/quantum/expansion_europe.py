"""Offline preparation and verified centre exchange for European QPU allocations."""
from engines.quantum.expansion_europe_digital import prepare_digital
from engines.quantum.expansion_europe_ising import prepare_ising
from engines.quantum.expansion_europe_ruby import prepare_ruby


EU="https://www.eurohpc-ju.europa.eu/eurohpc-ju-call-proposals-quantum-access-pilot-mode_en"
RES="https://www.res.es/en/services/access-and-calls"
BSC="https://www.res.es/es/sobre-la-res/nodos/marenostrum-5-bsc"
CEA="https://www-hpc.cea.fr/tgcc-public/en/html/toc/QuantumSoftwareStack.html"
CESGA="https://cesga-docs.gitlab.io/qmio-user-guide/first_steps.html"
BASQ="https://www.basquequantum.eus/en/about/basq-ibm-quantum-computing-services"
LRZ="https://doku.lrz.de/documentation-hpcqc-system-access-and-hpcqc-job-submission-via-mqss-adapter-2603423874.html"
PIAST="https://quantum.psnc.pl/en/piast-q/"
VLQ="https://it4innovations.github.io/quantum-as-a-service/"
EU_RIGHTS="Proyecto aprobado, alcance de investigación, publicación y reconocimiento según resolución; falta comprobar uso privado o comercial."
RES_RIGHTS="Investigación competitiva de instituciones elegibles. Deben documentarse publicación, agradecimientos, propiedad y uso de resultados del proyecto."


def _route(priority,name,provider,gateway,machine,pool,unit,access,rights,blocker,activation,source,capabilities,sources):
    return dict(priority=priority,name=name,provider=provider,gateway=gateway,machine=machine,
                pool=pool,unit=unit,access=access,rights=rights,blocker=blocker,activation=activation,
                source=source,sources=sources,capabilities=capabilities,entrypoint="engines.quantum.expansion_europe:prepare")


ROUTES={
    "qgreen-bsc":_route(3,"QGreen / EuroQCS-Spain","Qilimanjaro","BSC/Ona · EuroHPC","QGreen",
        "eurohpc-qgreen-award","QPU hours","EuroHPC Quantum Access Pilot o asignación RES/BSC específica",EU_RIGHTS,
        "Mantenimiento anunciado desde finales de noviembre a finales de diciembre de 2026. Sin asignación ni calibración verificada.",
        "Confirmar reapertura en EuroHPC y obtener tiempo gratuito, acopladores, rangos, precisión y protocolo físico de BSC.",
        EU,["analogue Ising","first system 10 fluxonium qubits","QiliSDK Schedule"],[BSC,"https://qilimanjaro-tech.github.io/qilisdk/en/main/tutorials/introductions/intro_annealing.html"]),
    "ruby-pasqal":_route(4,"Ruby / Pasqal","Pasqal","CEA/TGCC · Irene/Qaptiva","RUBY",
        "eurohpc-ruby-award","QPU hours","EuroHPC Quantum Access Pilot o proyecto abierto eDARI con CEA",EU_RIGHTS,
        "Faltan proyecto TGCC autorizado, cuota, conexión Qaptiva y layout calibrado del dispositivo Ruby.",
        "Obtener asignación para Ruby; cargar el dispositivo de myQLM del centro, validar el layout y la secuencia.",
        "https://docs.pasqal.com/qpu-emulators/qpus/",["100 neutral atoms maximum advertised","Orion Beta","Pulser / myQLM"],[EU,CEA]),
    "qblue-bsc":_route(5,"QBlue / Barcelona","Qilimanjaro","RES/BSC · Ona","QBlue",
        "res-bsc-ona-award","QPU hours","Asignación competitiva de la RES/BSC",RES_RIGHTS,
        "Faltan asignación, plataforma Qibo/Qililab facilitada por el centro y calibración de cúbits utilizables.",
        "Vincular el perfil de QBlue, el identificador de calibración y la cuota del proyecto RES; calibrar lectura.",
        BSC,["20 transmon qubits nominal","Qibo","OpenQASM2"],[RES,"https://www.bsc.es/supportkc/docs/Quantum/overview"]),
    "qred-bsc":_route(6,"QRed / Barcelona","Qilimanjaro","RES/BSC · Ona","QRed",
        "res-bsc-ona-award","QPU hours","Asignación competitiva de la RES/BSC",RES_RIGHTS,
        "Faltan asignación y calibración del chip QRed. El perfil de QBlue no acredita ningún cúbit de QRed.",
        "Verificar chip, calibración y distribución de lectura propios dentro de la asignación RES concedida.",
        BSC,["35 transmon qubits nominal","Qibo","OpenQASM2"],[RES,"https://www.bsc.es/supportkc/docs/Quantum/overview"]),
    "qmio-cesga":_route(7,"Qmio / Galicia","CESGA","CESGA · Slurm qpu","Qmio",
        "cesga-qmio-award","QPU hours","RES o qcalls del CESGA con proyecto autorizado",RES_RIGHTS,
        "Falta proyecto de centro con acceso a qmio, partición qpu y límite de tiempo concedido.",
        "Activar cuenta y VPN/centro admitido, cargar qmio-run y registrar ID Slurm y salida QPU.",
        CESGA,["32 advertised","Slurm qpu","QmioRuntimeService","QmioBackend"],[RES,"https://cesga-docs.gitlab.io/qmio-user-guide/examples.html"]),
    "piast-aqt":_route(9,"PIAST-Q / Poznań","AQT","EuroHPC/PSNC","PIAST-Q",
        "eurohpc-piast-award","QPU hours","Proyecto EuroHPC o convocatoria nacional de PSNC",EU_RIGHTS,
        "Faltan recurso asignado de PSNC, autorización institucional y correspondencia física con otras pasarelas AQT.",
        "Aportar ID físico devuelto en el recurso concedido, calibración y límite de dispositivo incluyendo carga iónica.",
        PIAST,["20 advertised","all-to-all","RZ, R, RXX","maximum 200 shots per test batch"],[EU,"https://www.psnc.pl/projects/piast-q/"]),
    "vlq-iqm":_route(10,"VLQ / Ostrava","IQM","IT4Innovations · LEXIS/HEAppE","VLQ",
        "eurohpc-vlq-award","QPU hours","Asignación EuroHPC/LUMI-Q para proyecto y recurso LEXIS",EU_RIGHTS,
        "Faltan proyecto y recurso LEXIS adjudicados, derecho de uso y calibración de resonador.",
        "Seleccionar sólo el resource LEXIS adjudicado y usar QProvider, compilación PRX/CZ/MOVE y recibo.",
        VLQ,["24 transmons","star resonator","MOVE, CZ, PRX","QHEAppE"],[EU,"https://docs.csc.fi/quantum-computing/devices/vlq/"]),
    "euro-q-exa":_route(11,"Euro-Q-Exa / Múnich","IQM","LRZ · MQSS","Euro-Q-Exa",
        "eurohpc-euroqexa-award","QPU hours","EuroHPC/LRZ, instancia y fase asignada del Munich Quantum Portal",EU_RIGHTS,
        "Faltan asignación y fase/identidad física vigentes de LRZ. No se suman la primera y las futuras máquinas.",
        "Resolver nombre exacto de EQE adjudicado, conectividad y contabilidad del centro; conservar calibración.",
        LRZ,["Crystal topology","R, CZ","MQSS adapter"],[EU,"https://munich-quantum-software-stack.github.io/MQSS-Interfaces/"]),
    "basq-ibm":_route(16,"BasQ / IBM Quantum System Two","IBM","Ikerbasque · BasQ Hub","ibm_basquecountry",
        "ikerbasque-basq-award","QPU seconds","Instancia autorizada del hub BasQ ligada a convenio Ikerbasque",
        "Convenio firmado: PI, confidencialidad, uso responsable y retorno al ecosistema según modalidad.",
        "Faltan convenio, instancia IBM autorizada del hub y cuota verificable para ibm_basquecountry.",
        "Vincular CRN/instancia autorizada, comprobar backend exacto y crédito de esa bolsa. La cuota IBM Open es distinta.",
        BASQ,["IBM Runtime SamplerV2","backend-bound ISA","System Two"],["https://www.basquequantum.eus/en/companies-and-public-administrations"]),
}


def prepare(route,case=None):
    if route not in ROUTES:
        raise ValueError("Ruta europea desconocida")
    if case is not None and not isinstance(case,dict):
        raise ValueError("El caso debe ser un objeto JSON")
    if route=="qgreen-bsc":
        prepared=prepare_ising(case)
    elif route=="ruby-pasqal":
        prepared=prepare_ruby(case)
    else:
        prepared=prepare_digital(route,case)
    prepared["route"]=route
    return prepared
