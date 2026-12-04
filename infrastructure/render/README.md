# Portal Qunbit en Render Free

Render sirve la interfaz común del PC y la tablet por HTTPS. El motor y los datos de la cuenta permanecen en el HP. El HP abre una conexión WebSocket saliente a su propio servicio Render y atiende las operaciones autorizadas con la misma API local. El titular puede acceder desde otra red con su correo y contraseña. El HP necesita estar encendido y conectado.

## Comprobar la conexión del HP

Al abrir Qunbit en Windows, la ventana consulta `GET /api/config` en la pasarela pública. La combinación de `engine_connected: true`, `mode: paper` y el origen público confirma una respuesta reciente de la API de cartera del HP. `GET /healthz` mide exclusivamente el proceso de Render. La primera consulta de configuración espera hasta ocho segundos si el conector está incorporándose. El arranque en frío de Render puede requerir más tiempo.

El conector reconoce la reanudación del sistema, descarta transportes sin peticiones durante diecisiete minutos y acepta una petición de reconexión del escritorio. Mantiene desactivados los mensajes WebSocket periódicos. El relevo autenticado descarta las peticiones antiguas pendientes. Si se desconectó durante una operación, comprueba el recibo en el diario antes de volver a enviarla.

El 3 de diciembre a las 16:42 CET la configuración remota indicó `engine_connected: false`; la API del HP seguía en paper. Windows aún marcaba como establecido un socket anterior a su última suspensión. A las 16:48:22 se comprobó desde el dominio público una respuesta positiva del HP tras sustituir el conector. El proceso de cartera conservó su PID. La prueba de integración reproduce el arranque en frío, el relevo de un socket abierto, la conservación de sesión y el descarte de una solicitud pendiente.

El acceso directo de Windows solicita confirmación antes de abrir el panel. Al confirmar, Qunbit recupera los observadores previamente activados en el HP. El informe del titular y la comparación de inventario requieren un corte guardado. El seguimiento del libro tras las primeras compras se reanuda mientras su diario indique que queda una observación pendiente. Cada proceso adquiere un cerrojo propio. [Pruebas de arranque](../../tests/test_performance_watchers.py)

El ranking horario se recupera desde `data/rank-forward.sqlite3`. El escritorio reconoce el proceso anterior de Windows mediante el mismo cerrojo que posee ese proceso. Para detener el ranking también en futuros arranques, ejecuta `python -m market_replay.rank_forward --stop` desde la raíz con el entorno del proyecto. Para reactivarlo expresamente, ejecuta `python -m market_replay.rank_forward`. Windows conserva tanto el diario como las franjas sin observación que dejó el apagado. [Protocolo del ranking](../../docs/RANK_FORWARD.md)

## Despliegue

| Ajuste | Valor |
|---|---|
| Tipo y plan | Un Web Service, instancia Free |
| Fuente | Repositorio privado con `dashboard/` e `infrastructure/render/gateway/` |
| Runtime | Node 24, raíz del repositorio |
| Build Command | `npm ci --prefix infrastructure/render/gateway --omit=dev` |
| Start Command | `node infrastructure/render/gateway/server.mjs` |
| Health check | `/healthz` |
| Secreto de entorno o archivo secreto de Render | `QUNBIT_CONNECTOR_TOKEN` |

1. En el HP, ejecuta `.\.venv\Scripts\python.exe -m infrastructure.render.connector prepare`. Guarda el valor generado en el campo secreto de Render mediante el mecanismo de despliegue. El fichero de origen se encuentra en `.tools/qunbit-render/device.token`, excluido de Git. El portal usa el origen HTTPS asignado en `RENDER_EXTERNAL_URL` y escucha en `PORT`.
2. Con el dominio real del servicio, ejecuta `.\.venv\Scripts\python.exe -m infrastructure.render.connector configure --origin https://SERVICIO.onrender.com`. El comando conserva la credencial existente. El arranque del conector para ese HP es `python -m infrastructure.render.launch` desde la raíz. El bloqueo interprocesos mantiene un solo conector activo.
3. La autoridad de la cartera es el backend en `127.0.0.1:8765`. El propietario se registra en su terminal local. El portal público admite el acceso por correo y contraseña a esa cuenta. Las sesiones usan cookies Secure, HttpOnly y SameSite. Las conexiones de dispositivo exigen su credencial de instalación y TLS. El gateway y el HP limitan independientemente las rutas y métodos transmitidos. Las fotos requieren sesión y su identificador de noticia. Los mensajes de red nunca incluyen destinos de red configurables.

Render Free duerme tras quince minutos sin tráfico entrante. Cuando un usuario abre el portal, el primer arranque puede tardar aproximadamente un minuto. Mientras está desconectado, el HP comprueba `/robots.txt`, la ruta a la que Render responde en su propia infraestructura durante la suspensión. Sólo abre el canal cuando detecta la respuesta del gateway ya despierto. El canal activo carece de temporizador de mensajes artificiales. Al perder una respuesta se indica el fallo y se espera una actualización de estado antes de reintentar. El servidor de Render carece de disco de cartera y la ruta de salud sólo comprueba el proceso web. La cuota gratuita se comparte con los demás servicios del workspace. [Limitaciones y tratamiento de robots.txt](https://render.com/docs/free) · [WebSockets en Render](https://render.com/docs/websocket)

## Ensayo reproducible

Desde la raíz, ejecuta los comandos siguientes.

```powershell
npm ci --prefix infrastructure/render/gateway --omit=dev
.\.venv\Scripts\python.exe -m unittest infrastructure.render.test_gateway -v
```

La prueba lanza el gateway Node, un conector WebSocket y una API Qunbit real en puertos temporales de loopback. Comprueba el acceso del titular, estadísticas, noticias, pausa, origen, reconexión y cierre de sesión. También crea un inversor de prueba, publica una fotografía superior a 16 KiB, registra un me gusta y comprueba la clasificación y el aislamiento de ambas sesiones.

## Comunidad de inversores

Cada miembro se registra con correo, contraseña y alias en `/community.html`. La cuenta social permite publicar y valorar fotografías y participar en una liga paper de 100 CHF. El alta social emplea una credencial propia y el correo actúa como identificador de acceso. La cookie de comunidad es independiente de la del titular. El HP guarda los perfiles, imágenes y movimientos de la liga en `community.sqlite3`. La copia cifrada permite restaurarlos y revoca las sesiones al restaurar. La liga consulta el libro público de Kraken de la autoridad en modo lectura. Cada ajuste de cartera requiere precios vigentes, cobra un 0,10 % por compra o venta y deja constancia de las cantidades, cotizaciones y costes.

El gateway sirve el formulario y los datos desde el mismo origen. Las escrituras exigen ese origen, JSON y una ruta admitida. Las fotos de usuarios se validan, se convierten a JPEG sin metadatos y tienen un máximo de 256 KiB. La petición completa admite 360 KiB. Ejecuta `python -m unittest tests.test_community -v` para comprobar los saldos y comisiones con precios controlados, las sesiones de dos perfiles y la restauración de sus publicaciones.

La modalidad que también aloja el motor requeriría capacidad persistente autorizada. [Servicio con disco](PERSISTENT.md) · [Migración de la cartera](MIGRATION.md)
