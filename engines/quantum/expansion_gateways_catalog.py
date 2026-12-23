"""Official device, access and allocation identities. A listing never establishes entitlement."""
ORIGIN="https://qcloud.originqc.com.cn/document/pyqpanda3-docs/en/tutorial/quantum-cloud-user-guide"
AQUILA="arn:aws:braket:us-east-1::device/qpu/quera/Aquila"
FORTE="arn:aws:braket:us-east-1::device/qpu/ionq/Forte-Enterprise-1"
BRAKET="https://docs.aws.amazon.com/braket/latest/developerguide/braket-devices.html"
TUNA="https://www.quantum-inspire.eu/kbase/tuna-operational-specifics/"
PASQAL="https://docs.pasqal.com/qpu-emulators/qpus/"
QI_RIGHTS="Uso investigador según concesión. Para utilizar comercialmente las salidas se exige permiso escrito de QuTech/TNO."
DEFAULT_RIGHTS="Pendientes el permiso del proyecto, la divulgación de la estrategia y el alcance de reutilización."
ROUTES={}


def add(slug, name, provider, gateway, machine, pool, unit, source, entrypoint,
        blocker, activation, *, priority=0, rights=DEFAULT_RIGHTS, family="digital",
        access="pendiente de acceso físico", canonical=None):
    ROUTES[slug]=dict(name=name,priority=priority,provider=provider,gateway=gateway,machine=machine,
                      pool=pool,unit=unit,access=access,rights=rights,blocker=blocker,
                      activation=activation,source=source,entrypoint=entrypoint,family=family,
                      physical_id=canonical)


add("origin-wukong-180","Origin Wukong 180","Origin Quantum","Origin QCloud","Wukong 180",
    "origin-research-allocation","shots",ORIGIN,"pyqpanda3.qcloud.QCloudService",
    "Faltan backend exacto del titular, habilitación y concesión de investigación.",
    "Vincular ID del chip, tarifa íntegra y asignación autorizada al programa.",priority=13)
add("aquila-braket","Aquila","QuEra","Amazon Braket","Aquila",
    "aws-braket-grant","tasks+shots",BRAKET,"boto3.client('braket').create_quantum_task",
    "Falta cobertura documentada de tarea, disparos, almacenamiento y actividad auxiliar.",
    "Acreditar cuenta, créditos y política sin excesos, ventana y depósito S3 autorizado.",
    priority=15,family="ahs",canonical=AQUILA)
# Alias channel, deliberately the same underlying device and wallet.
add("aquila-bloqade","Aquila por Bloqade","QuEra","Bloqade / Braket","Aquila","aws-braket-grant",
    "tasks+shots","https://queracomputing.github.io/bloqade-analog/",
    "bloqade.analog / Braket AHS IR","Bloqade utiliza el mismo servicio AWS.",
    "Usar la misma concesión que Aquila Braket y verificar la misma geometría.",family="ahs",canonical=AQUILA)
for n in (17,5,9):
    label=f"Tuna-{n}"
    add("tuna-"+str(n),label,"QuTech/TNO","Quantum Inspire",label,"qi-allocation","shots",TUNA,
        "qi backends list / qi files compile / qi run / qi jobs results",
        "No constan ID activo, autorización física, cupo ni derechos para esta finalidad.",
        "Obtener el ID dinámico, compilar para el backend y acreditar derechos.",priority=17 if n==17 else 0,
        rights=QI_RIGHTS,family="tuna",canonical="quantum-inspire:"+label.lower())
for chip in ("Baihua","ScQ-P5"):
    add("quafu-classic-"+chip.lower(),"Quafu clásico "+chip,"BAQIS","PyQuafu clásico",chip,
        "quafu-classic-account","shots","https://scq-cloud.github.io/apiref.html","quafu.Task / quafu.User",
        "Un catálogo con token clásico no acredita tarifa gratuita ni mapeo vigente.",
        "Verificar identidad del chip, cuota y permisos de la cuenta clásica.")
add("quafu-sqc","SQCLab / Quafu-SQC","BAQIS","Quafu-SQC","chip de la concesión SQC",
    "quafu-sqc-account","shots","https://quafu-sqc.readthedocs.io/en/latest/","engines.quantum.quafu_sqc.QuafuSQC",
    "SQCLab exige otra credencial y confirmación de gratuidad vinculada a ella.",
    "Usar el alta SQC existente y la calibración/cola autorizadas.")
add("speqtrum","SpeQtrum","Qilimanjaro","QiliSDK SpeQtrum","ID asignado en SpeQtrum","speqtrum-contract",
    "shots","https://qilimanjaro-tech.github.io/qilisdk/en/0.3.2/modules/speqtrum/speqtrum.html",
    "qilisdk.speqtrum.SpeQtrum.list_devices","El acceso beta/privado requiere usuario, modalidad y device.code confirmados.",
    "Examinar dispositivos digitales, analógicos y simuladores con la credencial concedida.")
add("forte-quantumbasel","Forte Enterprise, Arlesheim","IonQ","QuantumBasel","Forte Enterprise en QuantumBasel",
    "quantumbasel-contract","shots","https://ionq.com/news/ionq-and-quantumbasel-expand-long-term-partnership-in-next-generation-quantum-systems",
    "IonQ v0.4 / asignación QuantumBasel","El dispositivo suizo exige una asignación del centro.",
    "Obtener referencia de Arlesheim y equivalencia documentada con el identificador del backend.")
add("forte-braket","Forte Enterprise por Braket","IonQ","Amazon Braket","Forte-Enterprise-1; sede física por confirmar",
    "aws-braket-grant","tasks+shots",BRAKET,"boto3 Braket GetDevice / CreateQuantumTask",
    "El ARN de servicio no certifica un chip concreto en Arlesheim.",
    "Confirmar procedencia, coste completo y asignación AWS.")
add("openquantum-qbraid","Open Quantum enlazado con qBraid","Open Quantum","qBraid","ID Open Quantum de origen",
    "openquantum-spark","credits","https://docs.openquantum.com/qbraid/backends-targets/","qbraid.runtime.QbraidProvider",
    "Faltan vínculo con organización Spark, prioridad y consentimiento de divulgación validados.",
    "Despachar por el trabajador Open Quantum existente únicamente tras vincular la asignación.")
add("forte-qbraid","Forte por qBraid","IonQ","qBraid gestionado","Forte del catálogo; centro por confirmar",
    "qbraid-managed","credits","https://docs.qbraid.com/v2/sdk/user-guide/providers/getting-started",
    "qbraid.runtime.QbraidProvider.get_devices","Sin crédito gestionado ni prueba de sede física.",
    "Verificar el proveedor subyacente y el coste máximo del ID exacto.")
add("forte-azure","Forte por Azure Quantum","IonQ","Azure Quantum","target IonQ autorizado; confirmar sede",
    "azure-quantum-workspace","credits","https://learn.microsoft.com/en-us/azure/quantum/provider-ionq",
    "azure.quantum.Workspace.get_targets","Faltan target habilitado, ámbito del workspace y cobertura.",
    "Registrar target, región, cuota y coste de almacenamiento auxiliares.")
add("aqt-arnica","AQT directo / ARNICA","AQT","AQT ARNICA","recurso hardware del workspace","aqt-arnica-workspace",
    "shots","https://arnica.aqt.eu/api/v1/docs","qiskit_aqt_provider.AQTProvider.backends",
    "ARNICA es la pasarela; hacen falta workspace y recurso físico.","Confirmar que el recurso es hardware y su cuota.")
add("oqc-toshiko","Toshiko","Oxford Quantum Circuits","OQC Cloud","Toshiko", "oqc-contract","shots",
    "https://docs.oqc.app/task_management.html","qcaas_client.client.OQCClient",
    "Precisa QPU ID, ventana y contrato OQC. La antigua Lucy OQC es otro sistema.",
    "Obtener QPU ID y calibración; excluir los destinos retirados.")
add("tii-qibo","QPU TII","Technology Innovation Institute","Qibo Cloud","plataforma hardware QRC-TII",
    "tii-qrc-grant","shots","https://qibo.science/qibo-cloud-backends/stable/","qibo-cloud-backends / qibo-client",
    "El ejemplo público 'sim' no es un chip; falta la plataforma física autorizada.",
    "Vincular clave de plataforma TII, certificado de cuota y ruta de recuperación.")
add("iqcc-qolab","Qolab en IQCC","Qolab","IQCC cloud","configuración asignada en IQCC","iqcc-qolab-project",
    "allocation","https://qolab.ai/product","iqcc-cloud-client / configuración QUA del centro",
    "Faltan proyecto, configuración/calibración de pulso y mapa a Qolab en la instancia IQCC.",
    "Solicitar contrato de calibración, identidad y contenedor del centro.")
add("agate-logicalqubit","AGate","Logical Qubit Technology","Logical Qubit Cloud","AGate concedido",
    "logicalqubit-program","allocation","https://en.logicalqubit.com/","paquete OpenQASM para importación de centro",
    "La presentación comercial no especifica un contrato público verificable de ejecución.",
    "Obtener formato aceptado, asignación e ID de dispositivo del operador.")
for slug,title,gate,chip,pool,source,entry in (
    ("fresnel-pasqal","FRESNEL / Orion Beta","Pasqal Cloud","FRESNEL","pasqal-cloud",PASQAL,"pulser_pasqal.PasqalCloud"),
    ("fresnel-azure","FRESNEL por Azure","Azure Quantum","FRESNEL","azure-quantum-workspace","https://docs.pasqal.com/third-party-cloud-providers/","azure.quantum.Workspace.get_targets"),
    ("fresnel-ovh","FRESNEL por OVHcloud","OVHcloud","FRESNEL","ovh-quantum-project","https://docs.pasqal.com/third-party-cloud-providers/ovhcloud/","pulser_pasqal.OVHConnection"),
    ("fresnel-scaleway","FRESNEL por Scaleway","Scaleway QaaS","FRESNEL","scaleway-qaas-project","https://www.scaleway.com/en/docs/quantum-computing/additional-content/sdk-backend-compatibility/","Scaleway QaaS list_platforms"),
    ("jade-pasqal","JADE / Orion Beta","Jülich HPC","JADE","juelich-allocation",PASQAL,"Pulser / paquete del centro"),
    ("sol-pasqal","SOL / Orion Gamma","CINECA HPC","SOL","cineca-allocation",PASQAL,"Pulser / paquete del centro")):
    add(slug,title,"Pasqal",gate,chip,pool,"allocation",source,entry,
        "Faltan especificación operativa del chip, puerta de acceso y concesión propia.",
        "Verificar dispositivo y asignación de esta ruta; no transferir la bolsa Ruby.",family="neutral",
        canonical="pasqal:"+chip.lower())
for slug,title,operator,url in [
    ("origin-incentives","Origin Wukong Research Incentive","Origin Quantum","https://qcloud.originqc.com.cn/en/researchincentive"),
    ("ornl-qcup","Oak Ridge QCUP","OLCF / ORNL","https://docs.olcf.ornl.gov/quantum/quantum_access.html")]:
    add(slug,title,operator,"convocatoria de investigación","sistema concedido en propuesta",
        "origin-research-allocation" if slug=="origin-incentives" else "ornl-qcup-award","allocation",url,
        "dossier local y referencia numérica","La propuesta local no confiere derecho de uso.",
        "Acreditar entidad y elegibilidad, resultados y ventana; enviar solamente con representación autorizada.",
        family="application",access="borrador local, sin enviar")
