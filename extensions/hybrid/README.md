# Qunbit Extension 0.2.0 · beta.4 · control algorítmico

**Algoritmo independiente de análisis, investigación cuántica y simulación paper**, preparado para adjuntarlo después a Qunbit. Incluye el código nuevo, la copia íntegra del Qunbit aportado, un puente de funciones originales, un inventario de funciones y pruebas ejecutables.

La función principal combinada es `qunbit_extension.integration.propose_for_existing_qunbit`. Recibe precios y el estado de la cartera, incorpora funciones originales de Qunbit como características aprendidas, combina predicción clásica y características cuánticas simuladas, y optimiza conjuntamente activos y efectivo. El perfil predeterminado es **`algorithm`**: el algoritmo decide pesos, efectivo y tamaños, sin el tope fijo del 40 % invertido, sin reserva fija del 60 % en CHF y sin cupos heredados por compra/venta. Devuelve propuestas para su ejecutor paper independiente; el acoplamiento a la aplicación instalada queda para después.

## Qué se ha conservado

Se conserva íntegramente el archivo `Qunbit-codigo-fuente-1.1.0-beta.4.zip`: **607 archivos**, verificados por SHA-256, dentro de `qunbit_extension/resources/original_qunbit.zip`. El índice cuenta **2.662 definiciones Python**, de las que **1.587** están fuera de archivos de pruebas; incluye métodos privados, auxiliares y funciones anidadas. Estos números no significan 1.587 estrategias ni conexiones verificadas. Los archivos JavaScript, Java, fuentes y demás recursos también están preservados byte a byte.

No se ha modificado la instalación existente, la identidad visual ni el código de la copia original. El ZIP aportado se denomina beta.4 y su `pyproject.toml` declara 1.1.0b1: ambas referencias quedan registradas sin cambiarlas. El código preservado mantiene sus reglas históricas como referencia; el perfil nuevo usa control algorítmico por petición expresa del titular.

## Inicio rápido

La extensión se ha desarrollado y probado con Python 3.12.16. El Qunbit completo declara Python 3.14; mantén entornos separados. Los módulos analíticos originales incluidos en el puente se prueban individualmente desde un proceso aislado. Eso no equivale a haber ejecutado toda la aplicación original en 3.12.

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
python -m unittest discover -s tests -v
python -m qunbit_extension doctor
python -m qunbit_extension demo --output results/demo-01
```

En Windows también puedes revisar y ejecutar `scripts/run_local.ps1`. Las instalaciones descargan dependencias en el entorno independiente; el script no instala servicios ni cambia Qunbit.

La demo genera datos **sintéticos**, dos carteras paper separadas de 100 y 10.000 EUR, un registro SQLite, aprendizaje incremental, comparación de QUBO y una copia de respaldo verificada. Sus cifras comprueban el funcionamiento del software; no acreditan rentabilidad en mercados reales. Para repetirla, usa un directorio de salida nuevo.

## Usar el algoritmo combinado

```python
from qunbit_extension.integration import propose_for_existing_qunbit

proposal = propose_for_existing_qunbit(
    prices,                     # DataFrame: fechas UTC x activos; precios en CHF
    account=original_account,   # Estado real de la cuenta; importes en céntimos CHF
    quantum_enabled=True,      # Características cuánticas en simulador CPU local
)
```

`python -m examples.attach_later` ejecuta un ejemplo completo con datos sintéticos. El algoritmo puede elegir desde efectivo hasta inversión de todo el capital disponible. Los tamaños y la asignación se calculan con expectativas, covarianza y costes; no se fuerza una fracción fija de compra o de efectivo. La ejecución conserva la contabilidad, el saldo disponible después de comisiones, la cantidad que realmente se puede vender, los mínimos y pasos del instrumento, la liquidez observada, la cronología y la parada explícita del titular.

`adaptive_control.make_algorithm_broker(...)` crea el ejecutor paper con los topes estratégicos desactivados de forma explícita (`None`), sin sustituirlos por números artificialmente grandes. La optimización incluye efectivo como otro activo, con peso entre 0 y 1. El perfil es spot autofinanciado; no inventa efectivo, deuda ni inventario.

### Ejecutar la propuesta híbrida en paper

`controller.AlgorithmPaperController` conecta el modelo híbrido con el ejecutor. Recibe instrumentos y un broker creado mediante `make_algorithm_broker`, registra las cotizaciones con `observe(quote)` y calcula/envía órdenes con `rebalance(prices)`. Las órdenes se ejecutan únicamente al recibir una cotización posterior. Si el rebalanceo requiere ventas, primero envía esas ventas y espera sus ejecuciones; una llamada posterior puede reinvertir el efectivo realmente recibido. Conserva decisiones idempotentes y evita superponer rebalanceos con órdenes pendientes.

```bash
python -m examples.hybrid_paper --output results/hybrid-paper-01
```

Ese ejemplo conecta **características originales de Qunbit → modelo clásico y cuántico simulado → pesos dinámicos → órdenes paper → ejecuciones posteriores → registro SQLite**. El informe indica los precios sintéticos, costes y tiempos utilizados. No equivale a una ejecución en la instalación existente. `examples.attach_later` sirve para inspeccionar únicamente la propuesta y el contrato que recibirá Qunbit.

El contrato de `account` requiere `equity_cents`, `cash_cents`, `as_of`, `data_age_seconds` y `halted`. Si hay posiciones existentes, requiere también `current_weights` por símbolo o en el orden de las columnas. `fee_bps` indica el coste proporcional estimado por nominal negociado y `cash_rate` la remuneración del efectivo en el mismo periodo del modelo. Si no se suministra `fee_bps`, el informe declara expresamente coste cero asumido para investigación; el ejecutor cobra siempre el `CostModel` configurado, incluidas comisiones mínimas. Una cuenta ya invertida no se interpreta como si estuviera toda en efectivo.

Para reproducir el comportamiento histórico existe `allocation_control="legacy_reference"`, que consulta las reglas originales. **No está activado por defecto.** Las cuentas de simulación conservan su configuración inmutable; abre una cuenta nueva al cambiar de perfil para no reescribir el significado del historial.

## Funciones y módulos

| Área | Código nuevo principal |
|---|---|
| Algoritmo unificado y conexión a órdenes paper | `hybrid.py`, `integration.py`, `controller.py` |
| Control dinámico de capital, efectivo y ejecución paper | `adaptive_control.py` |
| QAOA, VQE, QUBO/Ising, QRC, VQC, kernels, QAE, QSP, QLSTM experimental, MIS, ruido, MPS | `quantum.py` |
| Carteras y rebalanceo | `portfolio.py` |
| Riesgo y estrés | `risk.py`, `execution.py` |
| Derivados, bonos y FX | `valuation.py` |
| Indicadores y estrategias | `indicators.py`, `strategies.py` |
| Fundamental, macro, noticias y reglas JSON | `analysis.py` |
| Modelos y aprendizaje con etiquetas maduras | `models.py` |
| Paper, replay y shadow | `execution.py`, `backtesting.py` |
| Métricas, walk-forward, purga, bootstrap, PSR/DSR/PBO | `validation.py` |
| Memoria, auditoría, versiones y rollback | `persistence.py` |
| Roles, costes y supervisión | `governance.py`, `providers.py` |
| Fuente original preservada y puente | `original_bridge.py`, `_original_worker.py`, `resources/original_qunbit.zip` |

El catálogo de capacidades y el índice de funciones de la entrega distinguen código ejecutado localmente, métodos experimentales, adaptadores opcionales y código original preservado. `docs/ALL_FUNCTIONS.csv` y `docs/ALL_FUNCTIONS.md` reúnen las definiciones del nuevo paquete y del original en una sola lista. Un proveedor instalado no se considera una conexión verificada; un método simulado no se considera una ejecución en una QPU.

## Reutilizar funciones originales

```python
from qunbit_extension.original_bridge import OriginalQunbitBridge

bridge = OriginalQunbitBridge()
result = bridge.call("momentum", {"prices": [100, 101, 102]})
```

El puente expone diez operaciones analíticas revisadas: momentum, tendencia semanal, cartera diversificada BTC/ETH/PAXG, distribución QAOA, torneo original, asignación cuántica por velas de cinco minutos, veto de pérdidas, veto de orden, veto de sesión de cartera y extracción causal de características originales. Momentum y tendencia original entran como variables del modelo aprendido, sin imponer sus antiguos porcentajes de exposición. Cada llamada trabaja sobre una copia temporal cuya integridad se verifica, sin heredar credenciales ni conectar proveedores. La separación de procesos evita conflictos de módulos; no se anuncia como sandbox para ejecutar código arbitrario.

Para recuperar todos los archivos originales en una carpeta nueva:

```python
from qunbit_extension.original_bridge import extract_original
extract_original("qunbit_original_review")
```

La función rechaza un destino existente. El resto de funciones originales permanece completo en el archivo preservado y se registra en `docs/ORIGINAL_FUNCTIONS.md`. No se activan automáticamente servidores, trabajos de hardware ni conexiones de esa aplicación.

## Backtest con tus datos

CSV mínimo: `timestamp,open,high,low,close,volume`. `timestamp` debe llevar zona horaria explícita y representar el cierre de la vela. Se admiten horas de disponibilidad mediante `available_at`; el runner de velas rechaza datos retrasados que requieren replay por recepción.

```bash
python -m qunbit_extension backtest datos.csv --source "mi proveedor y conjunto de datos" --data-kind historical --strategy trend --cash 100 --output results/backtest.json
```

El runner de velas admite tendencia, reversión a la media y momentum; ejecuta al cierre observado posterior a la decisión y calcula dinámicamente su asignación. Spread y volumen son hipótesis explícitas de backtest, no un libro reconstruido. Una referencia pasiva del 40 % figura únicamente como comparador estadístico, no como límite del algoritmo. DCA, grid, market making y pares generan propuestas propias; su simulación requiere un flujo de eventos y controles adecuados a esas órdenes y patas. No se certifica HFT desde velas.

La curva conserva posiciones valoradas al último precio, sin liquidación ficticia. Las métricas identifican si beneficio/aciertos/expectancy se refieren a periodos o a operaciones. Ratios indefinidos se exportan como `null`.

## API local opcional

```bash
python -m pip install ".[api]"
# Define QUNBIT_EXTENSION_TOKEN con un valor aleatorio privado de al menos 24 caracteres.
python -m qunbit_extension serve --port 8877
```

Se enlaza exclusivamente a `127.0.0.1:8877`, separado del puerto 8765 usado por Qunbit. `/health` informa del estado; `/v1/describe`, `/v1/providers`, `/v1/capabilities`, `/v1/analyze`, `/v1/allocate`, `/v1/qunbit/propose` y `/v1/openapi.json` requieren `Authorization: Bearer ...`. `examples/qunbit_sidecar_client.py` permite que el anfitrión Python 3.14 consulte el proceso independiente Python 3.12 usando solo la biblioteca estándar. No se proporciona una ruta de órdenes reales.

## Alcance de la verificación

Consulta `reports/TEST_REPORT.md`, `docs/QUNBIT_COMPARISON.md`, `docs/QUNBIT_RISK_COMPARISON.md` y `docs/QUANTUM_METHODS.md`. La entrega incluye resultados reproducibles y límites concretos. Las dependencias opcionales que no están instaladas se identifican como no ejecutadas. No se han utilizado credenciales de broker o QPU, ni comprobado hardware físico, ni instalado la extensión en el HP o la tablet, ni fusionado los dos proyectos.

El archivo original aportado es código, no el registro privado de operaciones de la cuenta. Esta entrega no puede demostrar rentabilidad real sin datos y evidencia independiente de ejecución, costes y saldo. Ningún resultado sintético o de backtest se presenta como tal prueba.

