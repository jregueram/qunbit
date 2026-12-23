"""Spanish, deterministic explanations from the evidence actually used by each role."""

# Each descriptor selects measured fields and meaningful units for this role.
# A missing field is never replaced with an invented value.
FIELDS = {
    1: "signals|Señales;change|Variación|%;threshold|Umbral absoluto|%",
    2: "net_margin|Margen neto|%;revenue_yoy|Crecimiento interanual de ventas|%;margin_change_pp|Cambio del margen|pp;roe_average_equity|Beneficio sobre patrimonio medio|%;liabilities_to_assets|Pasivo sobre activo|%;network_activity|Actividad en cadena|red",
    3: "eur_chf_change|Cambio EUR/CHF|%;eur_usd_change|Cambio EUR/USD|%;realized_daily_vol|Volatilidad diaria EUR/CHF|%;policy_rates|Últimos tipos publicados|tipos;usd_eur_spread_pp|Diferencial USD-EUR|pp;end|Última sesión de divisas",
    4: "count|Publicaciones;sources|Publicaciones por grupo;topics|Temas identificados;primary_count|Comunicados institucionales;contradictions|Coincidencias con dirección opuesta",
    5: "positive|Términos favorables;negative|Términos adversos;lexical_coverage|Titulares con coincidencias|%;balance|Balance léxico",
    6: "probability|Estimación local de subida|%;updates|Predicciones resueltas;mean_brier|Error Brier del modelo;empirical_brier|Error de la frecuencia previa;asof|Último movimiento EUR/CHF",
    7: "allocation|Techos por activo|caps;qaoa_asset|Selección del estudio histórico;p_optimal|Probabilidad del mínimo|%",
    8: "max_age_s|Mayor antigüedad|s;median_age_s|Antigüedad mediana|s;spreads_bps|Diferencial por activo|pb",
    9: "notional_chf|Exposición hipotética|CHF;post_gap_equity_chf|Patrimonio tras el choque|CHF;post_gap_maintenance_chf|Margen de mantenimiento|CHF;liquidation|Entraría en liquidación",
    10: "z_score|Distancia a la media en desviaciones típicas;training_sessions|Sesiones de referencia",
    11: "equity_chf|Patrimonio|CHF;weights|Peso por activo|%;hhi|Índice de concentración",
    12: "difference_chf|Diferencia entre saldos y patrimonio|CHF;reconciled|Dentro de tolerancia;assets|Saldos conciliados",
    13: "veto|Incidencia en controles;reasons|Motivos;cash_chf|Efectivo|CHF",
    14: "receipt_count|Recibos;statuses|Estados;fees_chf|Comisiones de la ventana|CHF",
    15: "turnover_chf|Importe bruto anual de los recibos|CHF;receipt_count|Recibos revisados",
    16: "total_chf|Valor conjunto|CHF;parts_chf|Valor por activo|CHF",
    17: "asset|Activo;selected|Mejor oferta observada;unit_cost_chf|Coste unitario con comisión paper|CHF",
    18: "route_count|Rutas observadas;edge_chf|Diferencial neto por unidad|CHF;from_venue|Ruta de compra;to_venue|Ruta de venta;positive|Diferencial positivo",
    19: "vol_recent|Volatilidad diaria reciente|%;vol_baseline|Volatilidad diaria de referencia|%",
    20: "pearson|Correlación de Pearson;sessions|Rendimientos diarios",
    21: "id|Variante seleccionada;parent|Variante de origen;validation_score|Puntuación en validación;descendants|Descendientes ensayados",
    22: "change_chf|Pérdida del escenario|CHF;after_chf|Patrimonio resultante|CHF;shocks|Choque por activo|%",
    23: "valued_chf|Liquidación teórica|CHF;mid_value_chf|Valor al precio medio|CHF;complete|Cobertura completa;unpriced|Activos sin libro",
    24: "cash_cents|Efectivo|cCHF;break_even_bps|Movimiento para cubrir costes|pb;covers_costs|Objetivo supera costes;cost_cents|Coste supuesto|cCHF",
    25: "min_edge_required_bps|Umbral orientativo por activo|pb;max_cost_asset|Activo más costoso",
    26: "checked|Libros examinados;crossed|Libros cruzados;older_than_60s_or_future|Cotizaciones fuera de plazo",
    27: "checks|Comprobaciones;issues|Incidencias;mode|Modo de ejecución",
    28: "quick_check|Integridad SQLite;disk_free_gib|Espacio libre|GiB;database_bytes|Tamaño del registro|B",
    29: "recent_hit_rate|Acierto en 20 resultados|%;prior_hit_rate|Acierto anterior|%;review|Revisión indicada",
    30: "scored|Predicciones resueltas;mean_brier|Error Brier medio;baseline_brier|Referencia al 50 %",
    31: "review_rows|Evaluaciones retenidas;cycles|Ciclos registrados;source_bytes|Tamaño del registro|B",
    32: "version|Actualizaciones;bias|Constante del modelo;weight|Peso de la variación previa;last_label|Último movimiento|label",
    33: "states|Estados visitados;mean_long_advantage|Diferencia media Q comprar/esperar;holdout_return|Resultado histórico reservado|%",
    34: "candidate_return|Candidato|%;cash_return|Efectivo|%;hold_return|Mantener euros|%;promotion|Promoción",
    35: "engine|Motor utilizado;regime|Régimen;reason|Motivo de selección;input_net_return|Suma de rendimientos|%",
    36: "last_cycle_ms|Duración del último ciclo|ms;budget_ms|Presupuesto|ms;logical_cpus|Procesadores lógicos;over_budget|Presupuesto superado",
    37: "status_counts|Trabajos por estado;next_eligible|Próximo trabajo elegible",
    38: "paper_fees_chf|Comisiones de la ventana|CHF;jobs|Trabajos revisados;budget_excess_jobs|Trabajos sobre presupuesto",
    39: "cycle|Ciclo contrastado;matched|Huellas coincidentes;retained|Manifiestos incluidos;source_sha256|Huella de origen",
    40: "latest_cycle|Último ciclo recuperado;restored_manifests|Manifiestos recuperados;quick_check|Integridad SQLite;verified|Contenido verificado",
}

SCOPE = {
    1: "El signo del movimiento frente al umbral determina si se estudian compras, ventas o una abstención.",
    2: "Compara ejercicios consecutivos de Apple y, por separado, la actividad de BTC y ETH en dos ventanas de siete días. La evolución de una empresa y la actividad de una red tienen ámbitos distintos.",
    3: "Compara EUR/CHF y EUR/USD durante veinte sesiones y mide el diferencial entre la tasa efectiva interbancaria USD y el tipo de la facilidad de depósito del BCE.",
    4: "Identifica temas en titulares y entradillas publicados. Una coincidencia indica cobertura periodística, sin estimar la reacción del precio.",
    5: "Cuenta vocabulario favorable y adverso en los titulares originales en inglés y español. Cobertura baja limita lo que puede inferirse del tono.",
    6: "Estima si la siguiente cotización distinta de EUR/CHF subirá. El agente de auditoría contrasta esas probabilidades con los desenlaces.",
    7: "El modelo calcula la distribución local de los techos de exposición. El perfil físico contrasta las mediciones del procesador con ese cálculo.",
    8: "Compara la edad de las cotizaciones y el diferencial visible. Mide los libros recibidos, sin estimar la latencia de envío de órdenes.",
    9: "Mide el efecto de una caída instantánea del 20 % sobre un derivado hipotético con exposición triple al efectivo.",
    10: "Sitúa el cruce EUR/USD frente a su propia distribución histórica. Una desviación grande puede mantenerse.",
    11: "El índice de concentración se acerca a uno cuando predomina un único saldo, incluido el efectivo.",
    12: "Contrasta el patrimonio con la suma de las valoraciones y admite hasta 0,02 CHF de diferencia.",
    13: "Revisa la parada de emergencia, el modo paper, el efectivo y las incidencias de conciliación comunicadas por la cartera.",
    14: "Resume las comisiones y estados de los últimos recibos que entregó el motor. Cada recibo corresponde a una ejecución registrada.",
    15: "Agrupa el volumen bruto en CHF por año de los recibos visibles. Para calcular impuestos harían falta datos fiscales y operaciones completas.",
    16: "Multiplica la cantidad de cada activo por su último precio disponible en CHF y suma las valoraciones.",
    17: "Compara el coste unitario de las ofertas disponibles, incluida la comisión paper declarada para la comparación.",
    18: "Compara compra a precio vendedor y venta a precio comprador entre sedes diferentes. La comisión considerada y la profundidad limitan el resultado.",
    19: "Compara la dispersión de los últimos diez rendimientos diarios EUR/CHF con la de las cincuenta sesiones anteriores.",
    20: "Un coeficiente positivo implica que EUR y USD tendieron a moverse en la misma dirección frente al franco en esta ventana.",
    21: "Clasifica variantes del estudio histórico por su puntuación en el tramo de selección. La prueba reservada se presenta aparte.",
    22: "Aplica choques simultáneos a las posiciones actuales. La pérdida calculada depende de los pesos de la cartera y de esos choques.",
    23: "Estima el valor de liquidar al mejor precio comprador visible con 10 pb de comisión, sin modelar volumen disponible ni deslizamiento adicional.",
    24: "Estudia una orden hipotética del 10 % del efectivo, con costes supuestos y un movimiento objetivo de 40 pb.",
    25: "Cuantifica el diferencial y los recargos declarados del escenario. Los importes exactos los calcula el motor según cantidad y redondeos.",
    26: "Comprueba que el precio comprador no supere al vendedor y que las cotizaciones tengan una antigüedad comprendida entre 0 y 60 segundos.",
    27: "Inspecciona tres propiedades del proceso: modo, autoridad real declarada y presencia de variables sensibles. Nunca expone sus valores.",
    28: "Ejecuta la comprobación rápida de SQLite y mide el espacio libre del volumen donde se guarda el registro.",
    29: "Señala revisión cuando la frecuencia de acierto de la regla diaria cae más de diez puntos porcentuales respecto al tramo previo.",
    30: "El error Brier disminuye al acercarse las probabilidades a lo que sucede. Compara los pronósticos resueltos con asignar siempre un 50 %.",
    31: "Cuenta informes y ciclos que conserva la base local. La política de retención permite que una parte de los detalles antiguos expire.",
    32: "Actualiza un modelo logístico usando el movimiento que se observa después de cada predicción válida de EUR/CHF.",
    33: "Compara la utilidad aprendida de mantener euros o efectivo en los estados visitados durante el estudio histórico.",
    34: "Contrasta el candidato con efectivo CHF y una posición pasiva en euros en las mismas fechas reservadas.",
    35: "Clasifica cinco rendimientos diarios. Si el modelo generativo local está ausente, falla o discrepa, identifica la regla que tomó el relevo.",
    36: "Contrasta la duración observada del último ciclo con el límite de tiempo asignado al proceso.",
    37: "Inspecciona la cola local y selecciona, entre los trabajos disponibles, el que antes caduca.",
    38: "Revisa las comisiones paper y los presupuestos declarados de investigación. La factura del proveedor de alojamiento queda fuera de esta medición.",
    39: "Compara la huella del ciclo confirmado con la de su réplica en un segundo SQLite local.",
    40: "Restaura la copia del manifiesto en memoria, comprueba su integridad y contrasta todas sus filas con el origen.",
}

WORDS = dict(
    buy="compra",
    sell="venta",
    hold="espera",
    filled="ejecutada",
    partially_filled="parcial",
    halted="parada activa",
    negative_cash="efectivo negativo",
    invalid_mode="modo incorrecto",
    reconciliation_required="conciliación pendiente",
    queued="en cola",
    running="en curso",
    ok="correcta",
    deterministic="regla determinista",
    up="alcista",
    down="bajista",
    flat="lateral",
    deterministic_default="regla local configurada",
    provider_unavailable="modelo local no disponible",
    model_disagreement="discrepancia con la regla",
    quota_exhausted="cupo agotado",
)


def display(value, unit=""):
    if value is None:
        return "Sin observación"
    if unit == "caps":
        return " · ".join(
            f"{a} {v['max_buy_target_pct']} %" for a, v in value["assets"].items()
        )
    if unit == "tipos":
        return (
            " · ".join(
                f"{'EFFR USD' if k == 'fed_rate' else 'Depósito BCE'} {display(v['value_pct'])} % ({v['date']})"
                for k, v in value.items()
            )
            or "Sin tipos publicados al corte"
        )
    if unit == "red":
        return (
            " · ".join(
                f"{a}: transacciones {display(v['transactions']['change'], '%')}, direcciones activas {display(v['active_addresses']['change'], '%')} hasta {v['last']}"
                for a, v in value.items()
            )
            or "Sin dos semanas consecutivas por red"
        )
    if isinstance(value, dict):
        return (
            " · ".join(
                f"{WORDS.get(k, k)} {display(v, unit)}" for k, v in value.items()
            )
            or "Ninguno"
        )
    if isinstance(value, list):
        return ", ".join(display(v, unit) for v in value) or "Ninguno"
    if isinstance(value, bool):
        return "Sí" if value else "No"
    if isinstance(value, (int, float)):
        if unit == "label":
            return "Subida" if value else "Bajada"
        if unit == "%":
            value *= 100
        if unit == "cCHF":
            value, unit = value / 100, "CHF"
        if isinstance(value, int):
            number = f"{value:,}".replace(",", ".")
        else:
            precision = (
                6
                if 0 < abs(value) < 0.01
                else (2 if unit in ("CHF", "GiB", "ms", "s") else 4)
            )
            number = (
                f"{value:,.{precision}f}".rstrip("0")
                .rstrip(".")
                .translate(str.maketrans(",.", ".,"))
            )
        return (number + " " + unit).strip()
    return WORDS.get(value, value)


def explain(role, last, status, report_at):
    last = last or {}
    metrics = last.get("metrics", {})
    if last.get("native_specialist") or ("native_specialist" in last and metrics.get("reference")=="USD"):
        # Never display the archived EUR/CHF labels for a native USD report.
        data_at=last.get("data_at")
        if isinstance(data_at,(float,int)):
            from datetime import datetime,timezone
            data_at=datetime.fromtimestamp(data_at,timezone.utc).isoformat()
        return dict(resumen=last["summary"],dictamen=None,referencias=[],evidencia=[],
            interpretacion=("El ZBook ha reproducido el cálculo con las mismas observaciones."
                            if status=="funcional" else "El especialista se abstuvo en esta evaluación."),
            influencia="Informe consultivo. Las órdenes paper conservan la revisión independiente de riesgo.",
            calidad=last.get("quality") or last["status"],fuente=last["source"],fecha_datos=data_at,
            fecha_informe=report_at)
    evidence = []
    for spec in FIELDS[role].split(";"):
        key, label, *unit = spec.split("|")
        if key in metrics:
            evidence.append(
                dict(
                    etiqueta=label, valor=display(metrics[key], unit[0] if unit else "")
                )
            )
    influence = {
        1: "Su señal del ciclo anterior delimita el lado de la operación. El motor comprueba costes, precios y riesgo.",
        7: "Limita las nuevas compras al techo calculado. El motor puede reducir posiciones con el agente suspendido.",
        4: "El motor comprueba por separado la recepción del boletín del BCE antes de abrir riesgo. Los temas periodísticos son consultivos.",
        32: "Sus actualizaciones alimentan el pronóstico y la auditoría del modelo EUR/CHF.",
    }.get(
        role, "Informe consultivo. La ejecución automática no consume este resultado."
    )
    if role == 7 and "allocation" not in metrics:
        influence = "Sin techo operativo disponible para nuevas compras."
    quality = last.get("quality") or last.get("kind") or "Sin evidencia"
    interpretation = SCOPE[role]
    if role == 7 and "qaoa_asset" in metrics:
        interpretation = "Estudio comparativo histórico con dos divisas del BCE."
    if status != "funcional":
        prefix = {
            "suspendido": "Agente suspendido. Se muestra el último informe guardado.",
            "pendiente": "Aún no hay una evaluación.",
            "error": "Error al calcular el informe.",
            "sin datos": "Faltan datos válidos para completar esta evaluación.",
        }
        quality = prefix.get(status, status) + " " + quality
    summary = last.get("summary", "Todavía no hay resultados para este rol.")
    if status in ("sin datos", "error") and not metrics:
        summary = (
            "El cálculo se abstuvo porque faltan entradas válidas, fechadas o suficientes."
            if status == "sin datos"
            else "El servidor registró un error al evaluar este rol."
        )
    verdict = metrics.get("dictamen")
    refs = metrics.get("referencias", [])
    if role == 7 and (op := metrics.get("allocation")):
        gaps = [
            (a, v["runner_up_gap"])
            for a, v in op["assets"].items()
            if "runner_up_gap" in v
        ]
        if gaps:
            evidence.append(
                dict(
                    etiqueta="Diferencia entre los dos estados locales más probables",
                    valor=" · ".join(f"{a} {display(gap * 100)} pp" for a, gap in gaps),
                )
            )
        verdict = "Los techos limitan la compra. Si dos estados tienen probabilidades parecidas, la elección del techo es menos nítida. Estas probabilidades describen el circuito, no la rentabilidad."
        refs = [
            dict(
                etiqueta="Método QAOA",
                fuente="Farhi, Goldstone y Gutmann",
                url="https://arxiv.org/abs/1411.4028",
                fecha_observacion=None,
                publicado="2014-11-14",
                capturado=None,
                ambito="Circuito variacional y distribución de estados.",
                limitacion=f"El estudio utiliza {op.get('qubits',2)} cúbits. La distribución local es la referencia de control.",
            )
        ]
        if op.get("profile") == "hardware_required":
            influence = "Tanto compras como ventas de estrategia requieren una medición física vigente para el activo y controles independientes de precio y riesgo."
            interpretation = "El cálculo local propone un techo. El servidor comprueba el identificador del trabajo IBM, sus mediciones, la coincidencia de las velas y el plazo antes de aplicar el dictamen físico."
            if not op.get("hardware", {}).get("applicable"):
                verdict = "A la espera de un resultado físico aplicable. La cartera sigue analizando propuestas."
        elif op.get("profile")=="committee_async_qpu":
            influence="Un dictamen físico vigente para el instrumento limita su exposición. El comité puede autorizar una orden paper mientras falta un dictamen aplicable."
            interpretation="Cada recibo identifica si intervino una medición de IBM y registra el tamaño autorizado por el comité."
            verdict="Se aplican los objetivos físicos válidos a sus respectivos instrumentos." if op.get("hardware",{}).get("applicable") else "Sin dictamen físico aplicable a estas entradas."
    if "native_specialist" in last:
        influence="Revisión consultiva. La ejecución y el control de riesgo permanecen en el ZBook."
    return dict(
        resumen=summary,
        dictamen=verdict,
        referencias=refs,
        evidencia=evidence,
        interpretacion=interpretation,
        influencia=influence,
        calidad=quality,
        fuente=last.get("source", "Sin fuente registrada"),
        fecha_datos=last.get("data_at"),
        fecha_informe=report_at,
    )
