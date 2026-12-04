"""Generate the complete function list and the 15-area feature map from real source."""
import ast
from collections import Counter
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "qunbit_extension"
rows = []


def add(group, labels, refs, status="local_implementation", note=""):
    for label in labels.split(";"):
        if label.strip():
            rows.append({"id": f"F{len(rows)+1:03d}", "area": group, "function": label.strip(),
                         "implementation": refs.split(";"), "status": status, "limitation": note,
                         "profitability_proven": False})


add("01 Predicción cuántica", "Dirección del siguiente periodo;Predicción de retornos;Series temporales;Clasificación de subida y bajada;Ensemble clásico y cuántico;Características no lineales", "hybrid.HybridInvestmentAlgorithm.propose;quantum.feature_transform", "experimental_simulator", "Predicción investigadora con etiquetas históricas maduras; no rendimiento prospectivo acreditado.")
add("01 Predicción cuántica", "QRC;Reservorio recurrente;Lectura ridge del reservorio", "quantum.QuantumReservoir", "experimental_simulator", "Reservorio genérico; no es copia del modelo privado de FirstQFM.")
add("01 Predicción cuántica", "PQFM;Proyección de observables;Kernel cuántico de fidelidad;Kernel proyectado;QML;QNN;VQC;Clasificación variacional", "quantum.projected_quantum_features;quantum.quantum_kernel;quantum.VariationalQuantumClassifier", "experimental_simulator", "Construcciones públicas genéricas; no reproducción de circuitos propietarios HSBC.")
add("01 Predicción cuántica", "QLSTM;Memoria recurrente con puertas cuánticas;Lectura entrenable de QLSTM", "quantum.QuantumLSTMFeatures;qlstm.TrainableQuantumLSTM.fit", "experimental_simulator", "Circuitos y lectura entrenados en simulador local sobre etiquetas maduras. Validación prospectiva pendiente.")
add("01 Predicción cuántica", "Embeddings hiperbólicos", "quantum.hyperbolic_embedding", "local_implementation", "Transformación clásica; no se presenta como ventaja cuántica.")
add("01 Predicción cuántica", "Probabilidad de fill", "models.make_calibrated_model;models.DelayedOnlineSGD", "requires_dataset_and_training", "Hay clasificadores/calibración; no hay modelo de fill entrenado con libros y ejecuciones etiquetadas.")

add("02 Optimización de cartera", "Media y varianza;Minimización de varianza;Presupuesto total;Límites de pesos;Objetivo de retorno;Penalización de rotación;Optimización multiobjetivo", "portfolio.mean_variance_weights")
add("02 Optimización de cartera", "Optimización CVaR;Escenarios de cola;Baseline HiGHS", "portfolio.cvar_weights")
add("02 Optimización de cartera", "Paridad de riesgo;Presupuestos de riesgo", "portfolio.risk_parity_weights")
add("02 Optimización de cartera", "Selección de activos;Cardinalidad;Enumeración exacta;Búsqueda local;Annealing clásico;Refinamiento clásico", "portfolio.select_cardinality;quantum.solve_qubo", "local_implementation", "Cardinalidad selecciona subconjunto equiponderado; no solver MIQP general.")
add("02 Optimización de cartera", "QUBO;Ising;Penalizaciones de igualdad;Restricciones binarias;QAOA;VQE;Muestreo de estados", "portfolio.portfolio_qubo;portfolio.add_equality_penalty;quantum.qubo_to_ising;quantum.solve_qubo", "experimental_simulator", "Hasta 12 variables en CPU. annealing usa Metropolis clásico; quantum_annealing simula evolución cuántica de campo transversal.")
add("02 Optimización de cartera", "Grafo de correlación;Diversificación;Concentración;Exposición sectorial", "governance.contagion_graph;risk.exposure_report")
add("02 Optimización de cartera", "MIS con reducciones;Heurística inspirada en qReduMIS", "quantum.reduce_mis;quantum.solve_mis;informed_mis.quantum_informed_mis", "experimental_simulator", "Reducciones iterativas con congelación guiada por QAOA local y contraste exhaustivo hasta 12 vértices. Implementación independiente.")
add("02 Optimización de cartera", "Redes tensoriales;Factorización MPS;Reconstrucción MPS;Truncamiento de vínculo", "quantum.statevector_to_mps;quantum.mps_to_statevector;tensor_portfolio.minimize_qubo", "experimental_simulator", "Factorización MPS local y optimización QUBO min-sum clásica exacta con presupuesto de ancho y memoria numérica.")
add("02 Optimización de cartera", "Asignación de capital;Pesos de cartera;Cartera dinámica;Cartera original BTC ETH PAXG", "integration.propose_for_existing_qunbit;original_bridge.OriginalQunbitBridge.call")
add("02 Optimización de cartera", "Construcción de carteras de bonos y ETF;Renta fija;Hedging con derivados;MIQP general;OR-Tools", "portfolio.optimize_weights;valuation.bond_duration;resources/original_qunbit.zip", "partial_requires_integration", "Optimizadores genéricos y valoración disponibles; restricciones instrumentales, cobertura conjunta y solver MIQP no integrados automáticamente.")

add("03 Rebalanceo", "Calendario de rebalanceo;Umbral de deriva;Cambios de posiciones;Coste de rebalanceo;Turnover;Plan autofinanciado;Control de frecuencia", "portfolio.should_rebalance;portfolio.rebalance_plan")
add("03 Rebalanceo", "Tendencia semanal original;Banda de rebalanceo original;Presupuesto semanal original", "resources/original_qunbit.zip:strategies/weekly_trend.py;resources/original_qunbit.zip:paper_trading", "original_preserved", "Puente de tendencia semanal probado; los demás flujos originales no activados.")
add("03 Rebalanceo", "Optimización de trayectorias;Programación binaria temporal QAOA;Evaluación conjunta de calendarios", "quantum.solve_qubo;portfolio.add_equality_penalty", "partial_requires_formulation", "Solvers y primitivas disponibles; falta formulación temporal completa con restricciones y datos del anfitrión.")

add("04 Refuerzo cuántico", "Política cuántica;Probabilidades de acciones;Acciones buy sell hold;Actualización con ventajas;Parámetros variacionales;Decisión estocástica y determinista", "quantum.QuantumPolicy", "experimental_simulator", "Política de investigación y actualización REINFORCE; no agente financiero entrenado ni exploración con dinero real.")
add("04 Refuerzo cuántico", "Recompensa neta ajustada por riesgo;Entorno de entrenamiento RL;Adaptación automática de régimen por RL", "models.make_rl_agent;backtesting.replay_quotes", "requires_dataset_and_training", "Los componentes no constituyen un entorno Gym completo ni una política rentable entrenada.")

add("05 Valoración", "Opciones europeas;Black-Scholes;Greeks;Volatilidad implícita;Opciones americanas;Árbol binomial;Monte Carlo antitético;Intervalos de error Monte Carlo;Precio de bonos;Yield de bonos;Duración;Convexidad;Forwards;FX forwards;Opciones FX", "valuation.black_scholes;valuation.black_scholes_greeks;valuation.implied_volatility;valuation.binomial_option_price;valuation.monte_carlo_option_price;valuation.bond_price;valuation.bond_yield;valuation.bond_duration;valuation.forward_price;valuation.forward_value;valuation.fx_forward;valuation.fx_option_price")
add("05 Valoración", "QAE;Estimación de amplitud;Estimación de expectativas;Distribuciones QPE;QSP;Secuencias de fases;Estimación de recursos de circuitos", "quantum.quantum_amplitude_estimation;quantum.quantum_expectation;quantum.quantum_signal_processing;quantum.state_diagnostics", "experimental_simulator", "QAE recibe amplitud conocida y simula su distribución; no implementa carga eficiente de un modelo financiero ni demuestra aceleración. QSP recibe fases, no las sintetiza.")

add("06 ML clásico", "Regresión logística;Ridge;Random Forest;MLP;SGD;Clustering;Aprendizaje supervisado;Aprendizaje no supervisado;Ensembles;Calibración temporal;Clasificación;Regresión", "models.make_model;models.make_ensemble;models.make_calibrated_model;models.calibrate_fitted_model")
add("06 ML clásico", "XGBoost;LightGBM;PyTorch;LSTM;Transformer;PPO;DQN;SAC", "models.make_model;models.build_torch_sequence_model;models.make_rl_agent", "optional_unverified", "Adaptadores lazy escritos; dependencias no instaladas y modelos no entrenados en esta entrega.")
add("06 ML clásico", "FinRL;FinBERT;Optuna;River específico;ADWIN específico;BGE embeddings", "resources/original_qunbit.zip:learning/optional_engines.py", "partial_requires_integration", "Se conserva el código original que exista; no se afirma un nuevo adaptador completo para cada framework. Online SGD/PSI aportan alternativas explícitas.")
add("06 ML clásico", "Aprendizaje continuo;Etiquetas maduras;Predict-before-learn;Predicción prequential;Normalización incremental;Persistencia de pesos;Recuperación de aprendizaje", "models.DelayedOnlineSGD")
add("06 ML clásico", "Selección de modelos;Champion challenger;Promoción por evidencia;Rollback;Genealogía de modelos;Comparación frente a modelo congelado", "persistence.Ledger;cli.learning_demo")

add("07 Análisis técnico", "SMA;EMA;RSI;MACD;Bollinger;ATR;VWAP;Momentum;Volumen;Volatilidad realizada;Tendencia;Soporte;Resistencia;Fibonacci;Patrones de velas;Pivotes confirmados;Divergencias;Sobrecompra;Sobreventa;Anomalías;Rupturas de canal;Regímenes;Análisis multitemporal", "indicators.compute_indicators;indicators.multi_timeframe_features")
add("07 Análisis técnico", "Seguimiento de tendencia;Reversión a la media;Estrategia momentum;Pares;Arbitraje estadístico;DCA;Grid;Market making", "strategies.generate_signals", "local_implementation", "Propuestas de investigación; pares no certifica cointegración y grid/market making exige caja/inventario explícitos.")
add("07 Análisis técnico", "Patrones chartistas arbitrarios;Escáner de todos los mercados en vivo", "resources/original_qunbit.zip:backend/markets.py;resources/original_qunbit.zip:paper_trading/universe_strategy.py", "original_preserved", "El código original queda íntegro; no todos los patrones imaginables ni fuentes activas están verificados.")

add("08 Fundamental y macro", "Ratios financieros;Balance;Flujo de caja;Valoración DCF;Descuento;Rentabilidad real;Inflación;Sorpresa macro;Tipos de interés;PIB;Desempleo;Calendario económico;Política monetaria;Conversión CHF EUR USD", "analysis.fundamental_ratios;analysis.discounted_cash_flow;analysis.real_return;analysis.macro_surprise;analysis.macro_events_as_of;analysis.fx_translate", "local_implementation", "Calcula sobre datos suministrados y disponibles en fecha; no incluye nuevas suscripciones a bases fundamentales.")
add("08 Fundamental y macro", "Noticias;Sentimiento;Credibilidad indicada;Relevancia;Caducidad de noticias;Filtrado por publicación y recepción;Conflicto entre noticias", "analysis.score_news", "local_implementation", "Léxico básico transparente; credibilidad de entrada no equivale a verificación independiente.")
add("08 Fundamental y macro", "Fuentes primarias;Traducción al español;Geopolítica;Boletines;Noticias sociales;Impacto de eventos;Correlaciones macro", "resources/original_qunbit.zip:agents;data.as_of_join;governance.contagion_graph", "original_preserved", "Se preservan fuentes y lógica original. Nuevas inferencias causales o feeds sociales no se anuncian como desplegados.")

add("09 Ejecución", "Señales de entrada y salida;Compra y venta;Posiciones long;Short paper configurable;Tamaño de posición;Órdenes market;Órdenes limit;Stop;Stop limit;Trailing stop;Caducidad;Cancelación;Fills parciales;Idempotencia;Conciliación;Comisiones;Deslizamiento;Spread;Financiación;Préstamo de corto;Persistencia tras reinicio;Fencing de autoridad", "execution.PaperBroker", "local_implementation", "Simulación spot; liquidación de derivados requiere su motor específico. No es una conexión real de broker.")
add("09 Ejecución", "Propuesta híbrida conectada a órdenes paper;Rebalanceo sobre posiciones existentes;Ventas liquidadas antes de reinvertir;Costes incluidos en el objetivo;Decisión idempotente con órdenes pendientes", "controller.AlgorithmPaperController", "local_implementation", "Controlador multiactivo por eventos; sólo cotizaciones observadas y ejecuciones posteriores. No opera dinero real.")
add("09 Ejecución", "TWAP;VWAP de ejecución;Smart routing;Coste total de ruta;Latencia de proveedor;Liquidez observada;Límite de participación", "execution.execution_schedule;execution.route_paper_order;providers.run_with_fallback;execution.PaperBroker")
add("09 Ejecución", "Replay de libro;Imbalance;Profundidad;Multiactivo;Multimercado;Day trading;Scalping;Swing;HFT experimental;Arbitraje multibróker;Riesgo de una sola pata", "backtesting.replay_quotes;resources/original_qunbit.zip:market_replay;resources/original_qunbit.zip:engines/execution/router.py", "original_preserved", "Código/replay conservado y runner genérico; ninguna rentabilidad HFT se infiere de velas.")

add("10 Riesgo", "VaR;CVaR;Exposición neta;Exposición bruta;Concentración;HHI;Número efectivo de posiciones;Correlación;Volatilidad;Drawdown;Pérdida diaria;Kelly fraccional;Sizing por stop;Apalancamiento;Estrés;Escenarios de crisis;Monte Carlo;Probabilidad de pérdida;Veto determinista;Kill switch;Desactivación de entradas", "risk.historical_var_cvar;risk.exposure_report;risk.drawdown;risk.fractional_kelly;risk.position_size;risk.stress_test;risk.monte_carlo_risk;risk.check_risk;execution.PaperBroker")
add("10 Riesgo", "Reserva original del 60 % CHF;Exposición original del 40 %;Parada original del 2 % por sesión;Veto original del 10 % DD;Veto original del 5 % diario;Límite original del 15 % por ticket;Límite original del 25 % por activo;Caducidad de dictamen QPU", "integration.propose_for_existing_qunbit;original_bridge.OriginalQunbitBridge.call;resources/original_qunbit.zip:paper_trading", "historical_reference_not_default", "Las reglas antiguas quedan conservadas y se pueden reproducir con legacy_reference. El perfil algorithm no aplica sus topes financieros fijos.")
add("10 Riesgo", "Control algorítmico de compras y ventas;Asignación dinámica de efectivo;Sin tope fijo del 40 %;Sin reserva fija del 60 %;Sin cupo fijo por ticket;Sin cupo fijo por activo;Venta del inventario completo;Ejecución paper con límites estratégicos None", "adaptive_control.optimize_dynamic_allocation;adaptive_control.check_dynamic_feasibility;adaptive_control.make_algorithm_broker", "local_implementation", "Perfil spot autofinanciado: saldo, costes, inventario, datos válidos y liquidez son condiciones de ejecución, no porcentajes estratégicos fijos.")
add("10 Riesgo", "Margen;Liquidación;Coberturas;Riesgo de contraparte;Riesgo de liquidez;Stop loss;Take profit;Riesgo CHF EUR USD", "resources/original_qunbit.zip:digital_twin/margin.py;execution.route_paper_order;analysis.fx_translate;valuation.black_scholes_greeks", "partial_requires_integration", "Lab/métodos genéricos y código original; ningún stop garantiza una pérdida máxima y no se habilitan derivados reales.")

add("11 Instrumentos", "Acciones;ETF;Bonos;Renta fija;Índices;Forex;Cripto;Materias primas;Metales;Futuros;Opciones;CFD;Derivados;Multidivisa;Instrumentos apalancados", "contracts.Instrument;contracts.AssetClass;valuation;resources/original_qunbit.zip:backend/cross_assets.py", "metadata_valuation_original_preserved", "La disponibilidad de metadatos/valoración no equivale a ejecución y liquidación completa en cada instrumento.")

add("12 Validación", "Backtest;Forward paper;Paper trading;Shadow;Replay;Walk-forward;Out of sample;Purged CV;Embargo;Control de etiquetas solapadas;Validación de datos;Prevención lookahead;Universo punto en el tiempo;Corporate actions;Trazabilidad de disponibilidad", "backtesting.backtest_bars;backtesting.replay_quotes;backtesting.shadow_evaluate;validation.walk_forward_splits;validation.purged_kfold_splits;data.validate_ohlcv;data.point_in_time_universe;data.adjusted_for_split;data.as_of_join")
add("12 Validación", "Retorno bruto y neto;CAGR;Sharpe;Sortino;Calmar;Profit factor;Aciertos;Máximo drawdown;Expectancy;Exposición;Turnover;Costes;Bootstrap por bloques;Significación Sharpe;Deflated Sharpe;PBO;Comparación buy and hold;Referencia efectivo", "validation.performance_metrics;validation.apply_transaction_costs;validation.block_bootstrap;validation.probabilistic_sharpe;validation.deflated_sharpe;validation.probability_backtest_overfitting;backtesting.backtest_bars", "local_implementation", "Requiere muestras y ensayos declarados; estadísticas no constituyen garantía de beneficio.")
add("12 Validación", "Registro verificable;Auditoría de cambios;Conciliación de fills;Pasaporte de evidencia;Auditoría independiente de rentabilidad real;Comparación con índices y depósitos actuales", "persistence.Ledger.verify;execution.PaperBroker.reconcile;governance.evidence_passport", "partial_requires_external_evidence", "Integridad local probada; auditor independiente, extractos de broker e índices/depósitos contemporáneos no aportados.")

add("13 Aprendizaje y evolución", "Memoria episódica;Memoria semántica;Memoria procedimental;Memoria operativa;Memoria de errores;Memoria neuronal;Memoria macroeconómica;Memoria evolutiva;Trazabilidad de modelos;Versiones;Rollback;Rechazo de degradación", "persistence.Ledger")
add("13 Aprendizaje y evolución", "Aprendizaje incremental real;Etiquetas retardadas;Entrenamiento de oportunidades observables;Comparación prequential;Checkpoint tras reinicio", "models.DelayedOnlineSGD;backtesting.shadow_evaluate;cli.learning_demo")
add("13 Aprendizaje y evolución", "Drift PSI;Genealogía de estrategias;Mutación acotada;Generación de candidatos;Evolución sin cambiar riesgo;Memoria de crisis;Autopsia de operaciones;Atribución mercado divisa costes", "governance.population_stability;governance.strategy_mutations;governance.crisis_similarity;governance.trade_autopsy")
add("13 Aprendizaje y evolución", "Reentrenamiento programado;Optuna automático;Liga evolutiva;Investigación continua de competidores;Evaluación continua de papers;Actualización autónoma validada", "resources/original_qunbit.zip:learning;resources/original_qunbit.zip:agents/research.py", "partial_requires_integration", "Código original y primitivas conservados; no se ha activado un servicio en segundo plano ni nuevas tareas recurrentes.")

add("14 Infraestructura híbrida", "Simulador statevector;Ruido de lectura;Mezcla despolarizante;Mitigación de lectura;Diagnóstico de estados;Límite de cúbits;Colas y fallback;Comparación tiempo calidad coste;Control de recursos;Cost Guardian;Selección de proveedor", "quantum.sample_counts;quantum.mitigate_readout;quantum.state_diagnostics;providers.run_with_fallback;governance.CostGuardian", "experimental_simulator", "Ruido simplificado y simulación CPU. La estimación declarada de coste no es facturación real verificada.")
add("14 Infraestructura híbrida", "Qiskit Aer;PennyLane;DuckDB;Parquet;MLflow", "providers.aer_sample_qasm;providers.pennylane_expectations;data.duckdb_query_parquet;data.export_parquet;providers.mlflow_log_run", "optional_unverified", "Adaptadores escritos; no instalados ni ejecutados en este entorno salvo los componentes que consten en doctor.")
add("14 Infraestructura híbrida", "IBM Quantum;IQM;Belenos;Quandela;Quafu;D-Wave Ocean;Leap;Rigetti;Quantinuum;Pasqal", "providers.provider_status;resources/original_qunbit.zip:engines/quantum", "original_or_contract_unverified", "Preservación según proveedor: algunos tienen código original completo y otros solo contrato; ver provider_status y comparación. Ninguna conexión física se revalidó en esta entrega.")
add("14 Infraestructura híbrida", "NautilusTrader;LEAN;VectorBT;PostgreSQL;pgvector;Valkey;LangGraph;LiteLLM;Ollama;llama.cpp;Groq;Gemini;OpenRouter;Hugging Face", "providers.provider_status;resources/original_qunbit.zip:engines/inference;resources/original_qunbit.zip:learning", "original_or_contract_unverified", "No se instalan automáticamente ni se afirma un despliegue conjunto. La base local SQLite es ejecutable.")
add("14 Infraestructura híbrida", "SQLite durable;Backups;Restauración verificada;Auditoría hash;API tipada;Autenticación local;Namespaces separados;Fallo por cuota desconocida;Recuperación por proveedor", "persistence.Ledger;api.create_app;integration.LegacyRegistry;providers.run_with_fallback")
add("14 Infraestructura híbrida", "Multicloud;Failover;Render;Oracle;Android;Windows WebView;TLS;RBAC;Cifrado de backups;Telegram;Monitorización", "resources/original_qunbit.zip:infrastructure;resources/original_qunbit.zip:android;resources/original_qunbit.zip:backend;resources/original_qunbit.zip:memory/vault.py", "original_preserved", "Código original íntegro; sin despliegue, instalación en dispositivos, conexión ni nueva configuración de servicios.")

add("15 Roles y funciones transversales", "40 roles del maestro;40 roles del inventario;Contratos entrada salida;Permisos;Presupuesto;Frecuencia declarada;Timeout observado;Métricas de ejecución;12 handlers deterministas;Parlamento alcista bajista;Abstención;Diversidad por grupos;Veto independiente;Abogado del diablo", "governance.role_specs;governance.create_builtin_coordinator;governance.RoleCoordinator;governance.parliament", "local_implementation", "Dos vistas de40 roles, no 80 LLM. La extensión vincula12 handlers y conserva los agentes originales completos; los demás contratos no se cuentan como agentes desplegados.")
add("15 Roles y funciones transversales", "MicroCapital;Gemelo digital;Escenarios alternativos;Grafo de contagio;Cortafuegos cognitivo;Swiss Tax Radar;Detector de caducidad;Editor de estrategia tipado;Estrategias JSON;Memoria Sync;Disaster Recovery", "execution.microcapital_check;backtesting.shadow_evaluate;governance.contagion_graph;governance.cognitive_firewall;governance.tax_review_packet;analysis.parse_strategy_dsl;analysis.evaluate_strategy_dsl;persistence.Ledger.backup;resources/original_qunbit.zip", "partial_local_and_original", "El cortafuegos es heurístico y no sandbox; el radar fiscal prepara revisión humana y no emite dictamen fiscal. El editor visual y sincronización completos son parte del original preservado.")


def inventory_new():
    definitions = []
    class Visitor(ast.NodeVisitor):
        def __init__(self, path):
            self.path, self.scope = path, []
        def visit_ClassDef(self, node):
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()
        def visit_FunctionDef(self, node):
            definitions.append({"origin": "extension", "file": self.path,
                                "qualified_name": ".".join(self.scope + [node.name]), "line": node.lineno,
                                "signature": ast.unparse(node.args), "docstring": ast.get_docstring(node),
                                "is_test": False, "runtime_verified": "see_test_report"})
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()
        visit_AsyncFunctionDef = visit_FunctionDef
    for path in sorted(PACKAGE.glob("*.py")):
        Visitor(str(path.relative_to(ROOT))).visit(ast.parse(path.read_text(encoding="utf-8")))
    return definitions


def main():
    resources = PACKAGE / "resources"
    original = json.loads((resources / "original_manifest.json").read_text(encoding="utf-8"))
    new = inventory_new()
    old = [{"origin": "original_preserved", **entry} for entry in original["definitions"] if not entry["is_test"]]
    combined = {"scope": "Python definitions: private helpers, nested functions and methods included; tests excluded",
                "new_definition_count": len(new), "original_definition_count": len(old),
                "total_non_test_python_definitions": len(new) + len(old), "functions": new + old}
    (resources / "all_functions.json").write_text(json.dumps(combined, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (ROOT / "docs" / "ALL_FUNCTIONS.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["origin", "file", "qualified_name", "signature", "line"], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(combined["functions"])
    manifest = {"version": "0.2.0", "review_date": "2026-12-04", "feature_count": len(rows),
                "counts_by_status": dict(Counter(row["status"] for row in rows)),
                "counts_by_area": dict(Counter(row["area"] for row in rows)),
                "feature_count_is_not_strategy_count": True, "all_features_verified": False,
                "original_files_preserved": original["files_preserved"],
                "original_non_test_python_definitions": len(old), "new_python_definitions": len(new),
                "physical_qpu_verified_this_delivery": False, "live_profitability_proven": False, "capabilities": rows}
    (resources / "capabilities.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    intro = ["# Matriz de funciones y alcance", "", "Cada fila conserva un elemento del inventario solicitado. Los estados distinguen implementación local, experimentos, adaptadores opcionales y código original preservado. Las filas no son estrategias independientes ni promesas de rentabilidad.", "",
             f"**{len(rows)} elementos funcionales** en 15 áreas; **{len(new)} definiciones Python nuevas** y **{len(old)} originales fuera de archivos de pruebas**.", "",
             f"La copia original conserva {original['files_preserved']} archivos exactos de beta.4. Se han probado los puentes analíticos especificados, no la aplicación completa ni todas sus conexiones. El perfil predeterminado algorithm elimina los topes estratégicos heredados por petición del titular.", "",
             "| ID | Área | Función | Estado | Implementación | Límite |", "|---|---|---|---|---|---|"]
    for row in rows:
        intro.append("| " + " | ".join([row["id"], row["area"], row["function"], row["status"], ", ".join(row["implementation"]), row["limitation"]]).replace("\n", " ") + " |")
    (ROOT / "docs" / "FEATURE_MATRIX.md").write_text("\n".join(intro) + "\n", encoding="utf-8")
    lines = ["# Todas las funciones Python juntas", "", f"Código nuevo: {len(new)} definiciones. Qunbit original fuera de pruebas: {len(old)}. Total: {len(new)+len(old)}.", "",
             "Se incluyen funciones, métodos, auxiliares privados y funciones anidadas. Las funciones de la UI JavaScript/Java permanecen en el código original íntegro, sin mezclarlas en este índice Python.", "",
             "| Origen | Archivo | Función o método | Firma |", "|---|---|---|---|"]
    for item in combined["functions"]:
        signature = item["signature"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {item['origin']} | `{item['file']}` | `{item['qualified_name']}` | `{signature}` |")
    (ROOT / "docs" / "ALL_FUNCTIONS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in manifest.items() if key != "capabilities"}, indent=2))


if __name__ == "__main__":
    main()
