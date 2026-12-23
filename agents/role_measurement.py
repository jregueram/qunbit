"""Typed readings from the model, independent of the correct letter and option order."""
from agents.role_checks import NATIVE_SPECS, INSUFFICIENT
import math

MODE = "measurement-v1"
VALUES = {7: ("varios", "uno", "cero"), 8: ("mayor", "menor", "igual")}

FLAGS = {23: "complete", 34: "beats_references"}
VALUES.update({role: ("verdadero", "falso", "sin_datos") for role in FLAGS})


def statements_for(role):
    native=NATIVE_SPECS[role][3]
    return (*native, INSUFFICIENT) if role in FLAGS else native


def prompt(role):
    if role in FLAGS:
        return (f'Lee el booleano {FLAGS[role]}. Expresa true como verdadero y false como falso. '
                f'Si falta evidencia usa sin_datos. Devuelve solo un objeto JSON con la clave "{role}" y esa palabra.')
    return {
        7: ("Lee accepted_timely como el número de resultados que cumplieron ambos controles. "
            "Expresa ese número con una palabra. Usa cero, uno o varios. "
            'Devuelve un objeto JSON con la clave "7" y la palabra elegida.'),
        8: ("Compara los números en segundos. ¿Es max_age_s mayor, menor o igual que median_age_s? "
            'Devuelve un objeto JSON con la clave "8" y la palabra elegida.'),
    }[role]


def applicable(role, choices, evidence):
    if role not in VALUES or set(choices)!=set("ABC") or set(choices.values()) != set(statements_for(role)):
        return False
    if role in FLAGS:
        return type(evidence.get(FLAGS[role])) is bool
    if role == 7:
        val=evidence.get("accepted_timely")
        return type(val) is int and val>=0
    return all(type(evidence.get(k)) in (int,float) and math.isfinite(evidence[k]) and evidence[k]>=0
               for k in ("max_age_s","median_age_s"))


def translate(role, options, reading):
    """Map only what the model actually said. Evidence is never an argument."""
    if role not in VALUES or reading not in VALUES[role] or set(options)!=set("ABC"):
        raise ValueError("Lectura de medida inválida")
    statements=statements_for(role)
    if set(options.values()) != set(statements):
        raise ValueError("Opciones incompatibles con esta lectura")
    selected=statements[VALUES[role].index(reading)]
    return next(key for key,value in options.items() if value==selected)

