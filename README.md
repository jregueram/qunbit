# Qunbit · motor paper 2026.12.23.39

El servidor de esta rama utiliza una sola autoridad de cartera simulada. Las referencias nuevas son USD y USDT. La documentación heredada más abajo conserva el contexto de la versión anterior. Para esta entrega se usa la pasarela privada de Tailscale. Los módulos compartidos de la pasarela HTTP se ejecutan localmente.

## Preparar una copia de desarrollo

1. Utilizar Python 3.14 en un entorno virtual vacío. Instalar las dependencias fijadas por el proyecto con `uv sync --frozen`. Los componentes opcionales para escritorio y QPU se instalan por separado según el equipo.
2. Con Node.js 22 a 26 instalar las dependencias de la pasarela local con `npm ci --prefix infrastructure/render/gateway --ignore-scripts --no-audit --no-fund`. La ruta conserva su nombre histórico.
3. Aprovisionar en privado el origen HTTPS de MagicDNS de cada instalación en `config/public-origin.txt`. El marcador de la copia pública es deliberadamente inválido. No publicar el origen del propietario, certificados, credenciales, registros de dispositivos, bases de datos ni almacenes de firma.
4. Para las pruebas instalar pytest en el entorno de desarrollo y ejecutar `python -m pytest tests/test_signal39.py tests/test_flags39.py tests/test_tailnet_bridge.py`. Las pruebas emplean datos sintéticos y la pasarela de prueba usa la interfaz local. No iniciar una segunda instancia sobre una cartera activa.
5. El distribuidor Android utiliza la plataforma 35 y la identidad de firma original. iOS requiere una instalación local de Xcode y su propia firma. Los entornos, modelos locales y el archivo de preservación histórica del puente híbrido se aprovisionan por separado. La reextracción de esa copia histórica necesita el manifiesto original y el archivo privado.

## Cambios

La predicción inicial conserva la señal técnica de espera. Un cambio de exposición requiere un objetivo explícito, controles de riesgo y autorización independiente. Una pérdida neta confirmada por el libro admite una salida protectora ante ausencia o espera agotada del comité. Mantiene el veto explícito, la parada del motor y las comprobaciones de mercado, vigencia y ejecución.

Los especialistas 23 y 34 pueden responder a las preguntas compatibles mediante una lectura booleana. La verificación conserva la respuesta original y admite los registros históricos. Los experimentos en sombra carecen de autoridad de ejecución.

En `scripts/zbook` se incluye la configuración opcional del equipo Windows. El plan de energía se consulta con `Power.ps1 -Mode Check`. `Apply` conserva los valores anteriores y `Restore` permite volver a ellos. El ajuste avanzado opcional requiere permisos de Windows. El supervisor y su módulo de rendimiento se instalan juntos en la carpeta local `.tools/qunbit-ollama-supervisor`. Solo se solicitan preferencias de ejecución para los procesos identificados. Mantener libres las rejillas de ventilación y respetar las protecciones de temperatura y batería.

La superación de los ensayos técnicos no acredita beneficios económicos.

---

# Qunbit 1.1 beta

Qunbit compara mercados y opera una cartera paper valorada en CHF. Windows y Android comparten interfaz, logotipo lima, sesión por correo y cartera. **Mercados** permite buscar instrumentos por nombre o símbolo y consultar su procedencia. **Resultados acumulados** muestra configuraciones analizadas, decisiones, compras, ventas y beneficio o pérdida después de costes. [Abrir Qunbit](https://qunbit-relay.onrender.com)

## Entrar desde el PC y la tablet

En Windows, abre el acceso directo **Qunbit** y pulsa **Aceptar**. La aplicación Python abre el mismo dashboard de Android en una ventana WebView2 y comprueba el trayecto desde Render hasta el HP. El menú **Conexión** permite repetir la comprobación. Puedes cerrar la ventana y seguir consultando la cartera desde la tablet mientras el HP esté despierto. [Conexión y despliegue](infrastructure/render/README.md)

En **Agentes → Análisis técnico**, cada compra indica la asignación semanal y el margen disponible para la estrategia intradía. La evidencia de cada mercado puede ampliar ese margen y retirar el cupo semanal. [Cálculo y condiciones de validación](docs/PRESUPUESTO_SEMANAL.md)

El HP abre una ventana titulada **Qunbit | Terminal del motor paper** con el ciclo, la cartera, la cobertura de precios, el estado de IBM y las últimas operaciones. La pantalla **Control del bot** muestra el último dictamen físico por mercado, su plazo y el efecto registrado. Una medición caducada permanece en el historial.

El diario privado de compras y ventas se actualiza en `operaciones_qunbit.json`, en la raíz del proyecto. Incluye la plaza, las unidades, la comisión y el coste de ejecución respecto al punto medio del libro observado. Un mismo recibo conserva los parámetros de costes que se aplicaron en su fecha.

Marca **Recordar mi sesión durante 30 días** al entrar para seguir identificado al cerrar y volver a abrir la app o el navegador en ese dispositivo. La casilla aparece desmarcada en la cuenta del titular y en la comunidad. Sin marcarla, la sesión termina al cerrar la sesión de navegación o al cumplirse doce horas. Cada dispositivo guarda únicamente una cookie de acceso opaca y la autoridad conserva su huella. **Salir** revoca esa sesión. Las demás sesiones del titular y la sesión independiente de comunidad conservan su propio plazo.

En Windows abre **Qunbit.pyw**. En Android abre el cliente distribuido con el dominio de Render incorporado. Introduce el mismo correo y contraseña de titular en ambos dispositivos. El portal público permite entrar en la cartera ya provisionada en el HP. Cada dispositivo recibe su propia sesión. La integración opcional de Google del backend requiere un cliente OAuth del titular. El acceso disponible en el portal Render se realiza con correo y contraseña.

El alojamiento usa un servicio **Render Free**. El HP conserva los datos y atiende las solicitudes a través de una conexión saliente cifrada. Debe estar encendido y conectado para consultar la cuenta y operar. Cerrar la interfaz mantiene el motor en marcha. Tras un periodo de inactividad, el primer acceso al servicio gratuito puede tardar aproximadamente un minuto. [Despliegue y reconexión](infrastructure/render/README.md) · [Condiciones del servicio gratuito](https://render.com/docs/free)

Para instalar el entorno del HP con Python 3.14 y uv, ejecuta `.\scripts\install.ps1`. Desde la raíz, `python -m backend.server` inicia la autoridad en primer plano usando las dependencias del proyecto. El perfil del conector privado y las bases se guardan fuera del código distribuido. La cartera inicial de una instalación nueva es de 10.000 CHF paper. La cartera existente conserva su propio historial.

## Trading algorítmico

En **Estadísticas**, el estudio semanal compara cuatro carteras que parten del mismo saldo en CHF. Puedes seguir la tendencia de BTC, ETH y PAXG, el cálculo exacto del HP, la decisión híbrida con IBM y la compra pasiva. El estudio conserva cada señal, la fecha a partir de la que puede ejecutarse y los costes de los libros que recibe. En la cartera del titular, esa tendencia limita las nuevas compras automáticas. Los recibos y el informe privado permiten medir el resultado de sus propios ingresos, posiciones y órdenes. [Estrategias contrastadas](docs/ESTRATEGIAS_Y_QPU.md) · [Estudio en ejecución](docs/DIVERSIFIED_QPU.md)

El motor combina una señal técnica previa, velas cerradas de cinco minutos, el mejor precio comprador y vendedor con su volumen, el estado del boletín primario y los límites de riesgo. Reevalúa cuando cambian las condiciones o vence una espera. Una oportunidad seleccionada puede quedar vetada por antigüedad, exposición, coste, liquidez o pausa del titular. Las órdenes elegibles se ejecutan automáticamente en el diario paper. Los controles de pausa y reanudación gobiernan la cartera entera.

La modalidad de 1.1 beta consulta al comité y aplica el límite de exposición de la QPU cuando existe un dictamen físico vigente para el instrumento. Un objetivo físico del 0 % impide aumentar la exposición. Si IBM está en cola, el resultado caduca o la medición queda inconclusa, el comité puede aprobar una operación paper y el recibo indica **sin dictamen QPU**. Siguen siendo necesarios un libro fresco con volumen, margen suficiente tras costes y los controles de riesgo. La modalidad estricta exige un dictamen físico utilizable para operar. El modelo QAOA de tres cúbits contrasta ocho objetivos, desde 0 hasta 12 % del patrimonio. [Cómo decide el motor](docs/ENGINE_V2.md) · [Dos trabajos físicos y sus resultados](docs/AUDITORIA_ALGORITMO.md)

Una captura del HP reunió 4.302 instrumentos distintos en 6.473 productos. Kraken, Gate y MEXC aportaron 4.288 mercados spot. Taiwán aportó 1.957 acciones y 201 ETF con cierre diario, el Tesoro de EE. UU. aportó precios de subasta de 24 bonos y notas, Swissquote cotizó oro y plata OTC y Alpha Vantage aportó el cierre de IBM. Las operaciones requieren profundidad fechada y conversión verificable a CHF. [Cobertura por plaza y limitaciones](docs/CROSS_ASSETS.md)

## Agentes, noticias y comunidad

Las fichas de los cuarenta agentes muestran fuente, fecha, evaluación y explicación. Sus entradas incluyen Kraken, Bitstamp, referencias y tipos del BCE, la SEC, la Reserva Federal, el Banco Nacional Suizo y actividad diaria de redes. El lector de noticias combina originales de BBC Mundo con noticias económicas y comunicados. Argos aporta el modelo empleado para traducción local al español. Los artículos conservan el vínculo al editor, las horas de publicación y recepción y su miniatura cuando el editor la suministra. [Catálogo de agentes](docs/AGENTS_V2.md)

En **Comunidad de inversores** puedes crear un perfil con correo, contraseña y alias público, publicar una fotografía con texto, dar me gusta y buscar por @alias. La liga comienza con 100 CHF virtuales por perfil, permite asignar un porcentaje a un activo y ordena a los participantes por rendimiento desde el alta. La comisión del reto es del 0,10 % por operación. La sesión y los saldos de la liga son independientes de la cartera del titular. [Abrir la comunidad](https://qunbit-relay.onrender.com/community.html)

## Contabilidad y custodia

Las aportaciones paper quedan identificadas por moneda. El P/L neto es el patrimonio valorado en CHF menos las aportaciones. El registro de cada ejecución incorpora el diferencial, el deslizamiento y la comisión del modelo. Puedes observar direcciones públicas BTC o ETH mediante un nodo propio. Las claves de firma permanecen fuera del sistema y cada saldo observado se contabiliza aparte del capital paper.

## Verificación

Desde el entorno instalado, `python -m unittest discover -s tests -v` ejecuta la suite del proyecto. La comparación de estrategias usa la captura archivada mediante `python -m market_replay.strategy_comparison`. El ensayo `python -m paper_trading.v2_measure --public --seconds 45` abre una cartera temporal para medir el flujo público. El historial de pruebas distingue capturas de mercado, ensayos controlados y comprobaciones de la instalación. [Estado actual](PROJECT_STATE.md) · [Informe de pruebas](TEST_REPORT.md) · [API](docs/API.md) · [Seguridad](SECURITY.md)


## Archivo de operaciones para estudio

El motor del HP mantiene `operaciones_qunbit.json` en la carpeta principal del proyecto. Incluye todas las ejecuciones de la cartera paper, desde los primeros recibos de Kraken hasta las compras y ventas del catálogo multiactivo. Cada registro conserva hora UTC, precio, cantidad, flujo de caja en CHF, comisión, origen, datos de mercado y las decisiones de comité o de hardware disponibles en ese momento. Las aportaciones aparecen por separado. Los indicadores que surgieron en versiones posteriores pueden faltar en recibos antiguos.

El archivo se reemplaza de forma atómica después de registrar operaciones. Puedes copiarlo mientras opera el motor. Los totales y las operaciones de cada copia proceden de una sola lectura coherente de SQLite. La copia permanece en el HP y queda excluida de Git y del paquete distribuible.
