"""Conservative after-the-fact audit of old free-text opinions against their own paper record."""
import math
import re
import unicodedata


def _fold(text):
    text = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def _result(state, reason):
    return {"state": state, "reason": reason}


def _known_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def check(role, source, text):
    """Judge an entire historical note. Exact source wording is the positive control.

    A matching number alone cannot establish a sentence's explanation or causal conclusion.
    """
    if type(role) is not int or not 1 <= role <= 40 or not isinstance(source, dict) or not isinstance(text, str):
        return _result("unverified", "Faltan el rol, su observación o el texto que debe contrastarse.")
    note = _fold(text).strip(" .")
    if not note:
        return _result("unverified", "No hay dictamen para contrastar.")
    metrics = source.get("metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    if role == 38:
        fees = metrics.get("paper_fees_chf")
        # This matches the sentence asserting zero fees, never «no es cero» or zero pending jobs.
        zero_fee = re.search(r"\b(?:el coste de ejecucion|las comisiones(?: paper)?|el coste paper) "
                             r"(?:es|son|fue|fueron|asciende a|ascienden a) "
                             r"(?:cero\b|0(?:[.,]0+)?(?:\s*chf)?(?![\d.,]))", note)
        if _known_number(fees) and fees > 0 and zero_fee:
            return _result("contradicted", f"El registro mide {fees:.2f} CHF de comisiones paper; la nota afirma coste cero.")
    if role == 5 and isinstance(source.get("source"), str) and source["source"].strip():
        if _known_number(metrics.get("headlines")) and metrics["headlines"] > 0:
            if re.search(r"\b(?:falta la fuente|sin fuente|ausencia de registros)\b", note):
                return _result("unverified",
                    "Hay fuentes identificadas y titulares registrados. La cobertura léxica no demuestra que falten registros.")
    if role == 32 and "discrepancia" in note:
        evidence = _fold(str(source.get("summary", "")) + " " + str(metrics.get("dictamen", "")))
        if "discrepancia" not in evidence and not any(k in metrics for k in ("discrepancy","discrepancia")):
            return _result("unverified", "La versión del SGD está registrada. La observación no acredita la discrepancia mencionada.")
    for value in (source.get("summary"), metrics.get("dictamen")):
        if isinstance(value,str) and note == _fold(value).strip(" ."):
            return _result("supported", "La conclusión coincide con el resumen o dictamen del registro original.")
    return _result("unverified",
        "La nota es texto libre. La coincidencia parcial con el registro no acredita todas sus afirmaciones.")
