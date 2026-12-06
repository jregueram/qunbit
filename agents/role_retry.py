"""Neutral instructions for a repeat of the same specialist evidence check."""


def question(role, sample):
    evidence = sample["evidence"]
    original = sample["question"]
    if role == 8 and "max_age_s" in evidence and "median_age_s" in evidence:
        return (f"El libro informa de una antigüedad máxima de {evidence['max_age_s']} segundos y "
                f"una mediana de {evidence['median_age_s']} segundos. Compara la primera cantidad con "
                "la segunda sin redondear. Selecciona la frase que describe esa relación. " + original)
    if role == 9 and "post_gap_equity_chf" in evidence and "post_gap_maintenance_chf" in evidence:
        return (f"Patrimonio después del hueco: {evidence['post_gap_equity_chf']} francos. "
                f"Mantenimiento requerido: {evidence['post_gap_maintenance_chf']} francos. Compara "
                "ambos importes del mismo escenario y moneda. Selecciona la frase que expresa "
                "cómo queda el patrimonio respecto al mantenimiento. " + original)
    if role == 30 and "mean_brier" in evidence and "baseline_brier" in evidence:
        from decimal import Decimal
        from math import isfinite
        a, b = evidence["mean_brier"], evidence["baseline_brier"]
        if all(type(x) in (int, float) and isfinite(x) for x in (a, b)):
            da, db = Decimal(str(a)), Decimal(str(b))
            places = max(0, -da.as_tuple().exponent, -db.as_tuple().exponent)
            return (f"Error Brier del modelo: {da:.{places}f}. Referencia fija: {db:.{places}f}. "
                    "Compara ambas cantidades de igual escala sin redondear. "
                    "Selecciona la frase que expresa la relacion entre la primera y la segunda. " + original)
    if role == 37:
        counts = evidence.get("status_counts")
        if "next_eligible" in evidence and isinstance(counts,dict) and all(
                type(n) is int and n >= 0 for n in counts.values()):
            eligible = evidence["next_eligible"]
            identifier = "null" if eligible is None else str(eligible)
            return (f"En los datos de la cola, next_eligible vale {identifier}. "
                    f"El mapa status_counts contiene {len(counts)} categorías de estado. "
                    f"La suma de los trabajos en esas categorías es {sum(counts.values())}. "
                    "La existencia del campo en el informe no equivale a tener trabajos en él. "
                    "Considera el identificador y los dos recuentos al elegir la descripción. " + original)
        return "Compara el identificador y los recuentos de la cola que constan en la evidencia. " + original
    if role == 3:
        return ("El diferencial usd_eur_spread_pp es el tipo USD menos el tipo EUR, en puntos porcentuales. "
                + original)
    return "Revisa los datos y sus unidades. " + original


def accepted_questions(role, sample):
    """Exact documented presentations of this exercise for replay, without using its expected answer."""
    original = sample["question"]
    forms = [original, "Revisa los datos y sus unidades. " + original]
    if role == 37:
        forms.append("Lee los campos por separado. next_eligible es el identificador del siguiente trabajo; "
                     "null significa que el campo no identifica uno. status_counts registra las tareas por "
                     "estado; un objeto sin claves tiene cero estados registrados. Distingue un trabajo "
                     "identificado, una cola con estados y una cola sin registros. " + original)
    forms.append(question(role,sample))
    return tuple(dict.fromkeys(forms))
