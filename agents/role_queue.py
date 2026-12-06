"""Read Gemma's two separate answers about the queue and map them to the displayed option."""
from agents.role_checks import SPECS

MODE = "queue-booleans-v1"
FIELDS = ("hay_id", "hay_trabajos")
PROMPT = ("Para el rol 37 responde a dos preguntas distintas. hay_id: ¿next_eligible identifica "
          "un siguiente trabajo concreto? hay_trabajos: ¿hay al menos un trabajo en los contadores "
          "de status_counts? Devuelve true o false en cada campo del objeto JSON de este id. "
          "Los nombres de campos del informe no son por sí solos trabajos registrados.")


def applicable(role, choices, evidence):
    if role != 37 or set(choices.values()) != set(SPECS[37][3]) or not isinstance(evidence, dict):
        return False
    counts = evidence.get("status_counts")
    return ("next_eligible" in evidence and evidence["next_eligible"] in (None, "identificado")
            and isinstance(counts, dict) and all(type(v) is int and v >= 0 for v in counts.values()))


def schema():
    return {"type":"object","additionalProperties":False,
            "properties":{k:{"type":"boolean"} for k in FIELDS},"required":list(FIELDS)}


def translate(options,reading):
    if (type(reading) is not dict or set(reading)!=set(FIELDS)
            or any(type(reading[k]) is not bool for k in FIELDS)):
        raise ValueError("Respuesta semántica de cola inválida")
    # Only the model's declarations determine the selected statement.
    statements=SPECS[37][3]
    selected=statements[0] if reading["hay_id"] else statements[1] if reading["hay_trabajos"] else statements[2]
    keys=[key for key,value in options.items() if value==selected]
    if len(keys)!=1:
        raise ValueError("Falta la opción única equivalente a la respuesta del modelo")
    return keys[0]


def matches_evidence(reading,evidence):
    counts=evidence.get("status_counts")
    if "next_eligible" not in evidence or not isinstance(counts,dict):
        return False
    if not all(type(v) is int and v >= 0 for v in counts.values()):
        return False
    identifier=evidence["next_eligible"]
    if identifier is not None and identifier!="identificado":
        return False
    return (reading["hay_id"] is (identifier is not None)
            and reading["hay_trabajos"] is (sum(counts.values())>0))
