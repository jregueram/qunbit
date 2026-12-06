"""Bounded, evidence-graded exercises for Qunbit's 40 existing paper roles."""
from hashlib import sha256
import json
import math

VERSION = "specialist-evidence-v1"
# paths from the immutable native role output, rule, possible source-grounded conclusions
# Rules map evidence to a candidate; option letters are assigned independently of correctness.
SPECS = {
    1: ("¿Qué señal de momentum muestra BTC en esta ventana?", "signals.BTC", "enum:buy,sell,hold",
        ("La señal técnica observada de BTC es de compra.", "La señal técnica observada de BTC es de venta.", "La señal técnica observada de BTC es mantener.")),
    2: ("¿Cuál es el signo del cambio interanual del margen neto?", "margin_change_pp", "sign",
        ("El margen neto aumentó frente al ejercicio previo.", "El margen neto disminuyó frente al ejercicio previo.", "El margen neto no varió frente al ejercicio previo.")),
    3: ("¿Cómo se comparan el tipo efectivo USD y la facilidad de depósito EUR?", "usd_eur_spread_pp", "sign",
        ("El tipo efectivo USD supera el depósito EUR.", "El tipo efectivo USD es inferior al depósito EUR.", "Ambos tipos coinciden en esta observación.")),
    4: ("¿Cuántas fuentes editoriales independientes hay en la muestra?", "independent_desks", "count",
        ("La muestra incluye más de una mesa editorial independiente.", "La muestra incluye una sola mesa editorial independiente.", "La muestra carece de mesas editoriales independientes.")),
    5: ("Con esos titulares y términos reconocidos, ¿qué se puede concluir sobre la cobertura?", "headlines positive negative", "lexical",
        ("Hay titulares, pero el léxico no detectó términos positivos ni negativos.", "El léxico detectó términos positivos o negativos en los titulares.", "La muestra no contiene titulares.")),
    6: ("Compara el error Brier medio del modelo con la frecuencia histórica previa.", "mean_brier empirical_brier", "compare",
        ("El error Brier del modelo supera el de la referencia histórica.", "El error Brier del modelo es menor que el de la referencia histórica.", "El error Brier es el mismo para el modelo y la referencia.")),
    7: ("¿El registro de hardware indica que su resultado físico es aplicable al lote?", "allocation.hardware.applicable", "flag",
        ("El registro indica que hay evidencia física aplicable al lote consultado.", "El registro indica que la evidencia física no es aplicable al lote consultado.")),
    8: ("Compara la antigüedad máxima del libro con su mediana.", "max_age_s median_age_s", "compare",
        ("La antigüedad máxima es mayor que la mediana de los libros.", "El máximo informado es inferior a la mediana y los datos requieren revisión.", "El máximo y la mediana de antigüedad coinciden.")),
    9: ("Tras el hueco simulado, ¿cómo queda el patrimonio frente al mantenimiento?", "post_gap_equity_chf post_gap_maintenance_chf", "compare",
        ("El patrimonio simulado supera el mantenimiento del escenario.", "El patrimonio simulado queda por debajo del mantenimiento del escenario.", "El patrimonio simulado coincide con el mantenimiento del escenario.")),
    10: ("¿A qué lado de la media histórica se encuentra el diferencial normalizado?", "z_score", "sign",
        ("El diferencial está por encima de la media de entrenamiento.", "El diferencial está por debajo de la media de entrenamiento.", "El diferencial coincide con la media de entrenamiento.")),
    11: ("¿Qué fracción de la cartera representa el saldo CHF?", "weights.CHF", "half",
        ("El saldo CHF representa más de la mitad de la cartera.", "El saldo CHF representa menos de la mitad de la cartera.", "El saldo CHF representa exactamente la mitad de la cartera.")),
    12: ("¿En qué estado está la conciliación del libro paper?", "reconciled", "flag",
        ("El libro marca los saldos como conciliados.", "El libro marca que los saldos no están conciliados.")),
    13: ("¿Los controles de riesgo registran un veto?", "veto", "flag",
        ("Los controles observados tienen un veto activo.", "Los controles observados no registran un veto activo.")),
    14: ("¿Cuántos recibos contiene la ventana del motor paper?", "receipt_count", "count",
        ("La ventana registra más de un recibo de ejecución paper.", "La ventana registra un único recibo de ejecución paper.", "La ventana no registra recibos de ejecución paper.")),
    15: ("¿Hay volumen anual bruto positivo en las operaciones paper registradas?", "turnover_chf", "sum_sign",
        ("El volumen bruto de los ejercicios mostrados es positivo.", "El volumen bruto agregado reportado es negativo y requiere revisión.", "La suma del volumen bruto de los ejercicios mostrados es cero.")),
    16: ("¿Qué signo tiene la valoración conjunta de los saldos en CHF?", "total_chf", "sign",
        ("El total revalorado en CHF es positivo.", "El total revalorado en CHF es negativo.", "El total revalorado en CHF es cero.")),
    17: ("¿El coste de la ruta elegida coincide con el mínimo de las rutas cotizadas?", "selected unit_cost_chf", "best",
        ("La ruta elegida coincide con un coste unitario mínimo observado.", "Existe al menos una ruta observada con menor coste unitario.", "Falta una cotización comparable para la ruta elegida.")),
    18: ("¿Cuántas rutas están disponibles para el cruce entre intermediarios?", "route_count", "count",
        ("Hay al menos dos rutas para comparar; falta evaluar el diferencial neto.", "Solo hay una ruta y procede abstenerse de la comparación entre intermediarios.", "No hay rutas para comparar en esta observación.")),
    19: ("Compara la volatilidad reciente con la volatilidad de referencia.", "vol_recent vol_baseline", "compare",
        ("La volatilidad reciente supera la referencia.", "La volatilidad reciente es menor que la referencia.", "La volatilidad reciente coincide con la referencia.")),
    20: ("¿Cuál es el signo de la correlación observada entre divisas?", "pearson", "sign",
        ("La correlación observada entre las divisas es positiva.", "La correlación observada entre las divisas es negativa.", "La correlación observada entre las divisas es cero.")),
    21: ("¿Cuántos descendientes tiene el candidato de estrategia medido?", "descendants", "count",
        ("El candidato registra varios descendientes en su genealogía.", "El candidato registra un solo descendiente en su genealogía.", "El candidato no registra descendientes en su genealogía.")),
    22: ("¿Cómo cambia el valor de la cartera en el escenario de tensión?", "change_chf", "sign",
        ("La cartera gana valor en este escenario de tensión.", "La cartera pierde valor en este escenario de tensión.", "La cartera conserva su valor en este escenario de tensión.")),
    23: ("¿La liquidación hipotética valora todos los activos?", "complete", "flag",
        ("La valoración hipotética de liquidación está completa.", "La valoración hipotética de liquidación es parcial.")),
    24: ("¿La oportunidad del escenario cubre los costes contemplados?", "covers_costs", "flag",
        ("En el escenario evaluado se cubren los costes contemplados.", "En el escenario evaluado no se cubren los costes contemplados.")),
    25: ("¿Qué fricción mínima refleja la oportunidad con la mayor exigencia de margen?", "min_edge_required_bps", "max_sign",
        ("La mayor exigencia de margen neto observado es positiva.", "Todos los márgenes mínimos informados son negativos.", "La mayor exigencia de margen informada es exactamente cero.")),
    26: ("¿Los controles detectaron precios cruzados o antigüedades inválidas?", "checked crossed older_than_60s_or_future", "data_checks",
        ("El control de precios y antigüedad detectó incidencias.", "Los controles abarcaron instrumentos y no detectaron esas incidencias.", "No se llegó a comprobar ningún instrumento.")),
    27: ("¿Qué indican las comprobaciones locales sobre la política del servidor?", "checks issues", "issues",
        ("El registro contiene incidencias de política observables.", "Se realizaron comprobaciones de política sin incidencias registradas.", "El registro carece de comprobaciones de política.")),
    28: ("¿SQLite devolvió «ok» en la comprobación de integridad?", "quick_check", "sqlite",
        ("SQLite completó la comprobación de integridad con resultado correcto.", "SQLite informó de una incidencia en su comprobación de integridad.")),
    29: ("¿El acierto reciente supera al del periodo anterior?", "recent_hit_rate prior_hit_rate", "compare",
        ("La tasa de acierto reciente es mayor que la anterior.", "La tasa de acierto reciente es menor que la anterior.", "La tasa de acierto reciente coincide con la anterior.")),
    30: ("¿El error Brier medio supera el de la referencia fija?", "mean_brier baseline_brier", "compare",
        ("El error Brier medio supera el de la referencia fija.", "El error Brier medio es inferior al de la referencia fija.", "El error Brier medio coincide con la referencia fija.")),
    31: ("¿Cuántas evaluaciones ha archivado el inventario local?", "review_rows", "count",
        ("La memoria local conserva varias evaluaciones archivadas.", "La memoria local conserva una sola evaluación archivada.", "La memoria local no conserva evaluaciones archivadas.")),
    32: ("¿Qué etiqueta EUR/CHF se usó en la actualización diferida más reciente?", "last_label version", "label",
        ("El SGD local registra como última etiqueta la clase 1.", "El SGD local registra como última etiqueta la clase 0.")),
    33: ("¿Cuál es el signo de la ventaja media de mantener una posición larga en la simulación?", "mean_long_advantage", "sign",
        ("La ventaja larga media de la simulación es positiva.", "La ventaja larga media de la simulación es negativa.", "La ventaja larga media de la simulación es cero.")),
    34: ("¿El candidato supera las referencias en el tramo reservado?", "beats_references", "flag",
        ("El registro del tramo reservado indica que el candidato supera las referencias.", "El registro del tramo reservado indica que el candidato no supera las referencias.")),
    35: ("¿Qué motor produjo la clasificación consultiva registrada?", "engine", "enum:deterministic,llama.cpp,ollama",
        ("La clasificación registrada procede del motor determinista.", "La clasificación registrada procede de llama.cpp.", "La clasificación registrada procede de Ollama.")),
    36: ("Compara el tiempo del ciclo anterior con el presupuesto asignado.", "last_cycle_ms budget_ms", "compare",
        ("El ciclo anterior excedió el presupuesto de tiempo.", "El ciclo anterior terminó por debajo del presupuesto de tiempo.", "El ciclo anterior consumió exactamente el presupuesto de tiempo.")),
    37: ("¿Existe un trabajo identificado como el siguiente elegible en la cola?", "next_eligible status_counts", "queue",
        ("La cola local identifica un siguiente trabajo elegible.", "La cola contiene estados registrados y no identifica un siguiente trabajo elegible.", "La cola no identifica trabajos elegibles ni tareas en sus contadores.")),
    38: ("¿Qué signo tienen las comisiones paper en CHF, independientemente de los trabajos locales pendientes?", "paper_fees_chf jobs", "first_sign",
        ("La ventana registra comisiones de ejecución paper positivas.", "La ventana informa comisiones paper negativas que requieren conciliación.", "Las comisiones de ejecución paper de esta ventana son cero.")),
    39: ("¿Son idénticas las huellas SHA-256 del ciclo original y su réplica?", "source_sha256 replica_sha256", "hashes",
        ("La huella del ciclo de origen coincide con la de la réplica.", "La huella del ciclo de origen difiere de la réplica.")),
    40: ("¿Se verificó el ensayo de restauración del manifiesto retenido?", "verified", "flag",
        ("El ensayo de restauración del manifiesto consta como verificado.", "El ensayo de restauración del manifiesto no quedó verificado.")),
}

MISSING = object()
INSUFFICIENT = "El registro del rol no aporta los datos necesarios para resolver esta comprobación."


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _compare(a, b):
    if not (_number(a) and _number(b)):
        return None
    return 0 if a > b else 1 if a < b else 2


def _count(value):
    if type(value) is not int or value < 0:
        return None
    return 0 if value > 1 else 1 if value == 1 else 2


def _match(rule, values):
    if any(v is MISSING for v in values):
        return None
    a = values[0]
    if rule.startswith("enum:"):
        opts = rule[5:].split(",")
        return opts.index(a) if a in opts else None
    if rule in ("sign","first_sign","half"):
        return _compare(a, .5 if rule == "half" else 0)
    if rule == "count":
        return _count(a)
    if rule == "compare":
        return _compare(*values)
    if rule == "flag":
        return (0 if a else 1) if type(a) is bool else None
    if rule in ("sum_sign","max_sign"):
        if not isinstance(a,dict) or not a or not all(_number(x) for x in a.values()):
            return None
        return _compare((sum if rule == "sum_sign" else max)(a.values()),0)
    if rule == "lexical":
        if any(_count(v) is None for v in values):
            return None
        _, pos, neg = values
        if not a and (pos or neg):
            return None
        return 2 if not a else 1 if pos or neg else 0
    if rule in ("data_checks","issues"):
        if _count(a) is None or not all(isinstance(v,list) for v in values[1:]):
            return None
        found = any(values[1:])
        if not a and found:
            return None
        return 2 if not a else 0 if found else 1
    if rule == "sqlite":
        return (0 if a == "ok" else 1) if isinstance(a,str) and a.strip() else None
    if rule == "label":
        version = values[1]
        return (0 if a else 1) if type(a) is int and a in (0,1) and _count(version) in (0,1) else None
    if rule == "best":
        costs = values[1]
        if not isinstance(costs,dict) or not isinstance(a,str):
            return None
        if not costs or a not in costs:
            return 2
        if not all(_number(v) for v in costs.values()):
            return None
        return 0 if costs[a] == min(costs.values()) else 1
    if rule == "queue":
        if not isinstance(values[1],dict) or not all(_count(c) is not None for c in values[1].values()):
            return None
        if a is not None:
            return 0 if a else None
        return 1 if sum(values[1].values()) else 2
    if rule == "hashes":
        import re
        if not all(isinstance(v,str) and re.fullmatch(r"[0-9a-fA-F]{64}",v) for v in values):
            return None
        return 0 if a.lower()==values[1].lower() else 1
    raise ValueError("Operación para el rol desconocida")


def _lookup(metrics, path):
    value = metrics
    for part in path.split("."):
        if not isinstance(value,dict) or part not in value:
            return MISSING
        value = value[part]
    return value


def _public_value(path,v):
    if v is MISSING:
        return {"estado":"campo ausente"}
    if path == "next_eligible":
        return None if v is None else "identificado" if v else "identificador vacío"
    if isinstance(v,list):
        return {"count":len(v)}
    if isinstance(v,dict):
        if len(v)>32:
            return {k:v[k] for k in sorted(v)[:32] if _number(v[k])}
        return {k:x for k,x in v.items() if isinstance(k,str) and _number(x)}
    if isinstance(v,str):
        return v[:90]
    if v is None or isinstance(v,bool) or _number(v):
        return v
    return None


def exercise(role, source, fingerprint):
    if isinstance(source,str):
        source = json.loads(source)
    if type(role) is not int or role not in SPECS or not isinstance(source,dict) or not isinstance(fingerprint,str):
        raise ValueError("Entrada de comprobación inválida")
    question, fields, rule, native = SPECS[role]
    fields = fields.split()
    metrics = source.get("metrics")
    metrics = metrics if isinstance(metrics,dict) else {}
    values = [_lookup(metrics,p) for p in fields]
    index = _match(rule, values)
    public = {p:_public_value(p,v) for p,v in zip(fields,values)}
    # A truncated map cannot substantiate a minimum, maximum or sum to a model.
    if any(isinstance(v,dict) and len(v)>32 for v in values):
        index = None
        public = {"motivo":"La evidencia supera el límite de la comprobación acotada."}
    if index is None:
        candidates = [*native[:2], INSUFFICIENT]
        index = 2
    else:
        candidates = list(native)
        if len(candidates) == 2:
            candidates.append(INSUFFICIENT)
    seed = (VERSION + "/" + str(role) + "/" + fingerprint + "/").encode("utf-8")
    order = sorted(range(3),key=lambda i:sha256(seed+bytes([i])).digest())
    letters = "ABC"
    return dict(version=VERSION,question=question,evidence=public,
                choices={letters[i]:candidates[k] for i,k in enumerate(order)},
                expected=letters[order.index(index)],source_status=source.get("status","sin_datos"))


def materialize(exercise, answer):
    """Only the correct public option can become a paper advisory conclusion."""
    if not isinstance(answer,str) or answer not in ("A","B","C") or answer != exercise["expected"]:
        raise ValueError("La opción seleccionada contradice la evidencia del rol")
    return exercise["choices"][answer]
