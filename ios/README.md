# Qunbit para iPhone y iPad

El proyecto abre la misma página HTTPS de cuenta individual que el resto de clientes. El menú de secciones también abre el acceso del administrador. Cada portal aplica su propia sesión y comprueba los permisos en el servidor. El proyecto usa UIKit y WebKit con destino mínimo iOS 17.

En Xcode, abre `Qunbit.xcodeproj`, elige el esquema compartido `Qunbit` y selecciona un simulador de iPhone o iPad. Las pruebas del esquema comprueban el origen permitido y la configuración de segundo plano. La acción **Qunbit iOS** compila, ejecuta pruebas y abre la app en un simulador de iPhone. Las instalaciones físicas y TestFlight requieren la firma del titular. El identificador propuesto es `ch.qunbit.terminal`.

## Aportación voluntaria

En el portal, inicia sesión con una cuenta individual. En el botón **Cómputo**, el titular puede activar o parar la aportación de esa instalación, incluso después de cerrar sesión. El alta manda la cookie de miembro por HTTPS al mismo origen. Las solicitudes posteriores envían una credencial aleatoria de 256 bits guardada en el llavero de ese dispositivo. La ficha identifica la familia iPhone/iPad y un intervalo de núcleos. El móvil no envía nombre personal, número de serie ni correo en los trabajos. La pasarela conoce la cuenta durante el alta y la red sigue viendo los datos de conexión normales.

El único trabajo admitido es resumir hasta 32 rendimientos públicos en puntos básicos. El servidor verifica el resultado antes de contabilizarlo. El dispositivo requiere alimentación externa, temperatura aceptable y conexión sin medir. La modalidad de bajo consumo y la red móvil detienen la aportación. La baja detiene el trabajo local e intenta revocar la credencial en el servidor. Si la conexión falla, conserva la solicitud de baja hasta poder confirmarla.

iOS decide cuándo concede tiempo a BGProcessingTask y puede interrumpirlo. No hay calendario garantizado. Una revisión en dispositivo físico debe verificar la ejecución oportunista, consumo y revocación antes de distribuir la beta. El cliente no incorpora inferencia local de Qwen, autoactualización de APK ni todos los puentes específicos de Android. El proyecto se distribuye inicialmente como código fuente.

Fuentes: [BGProcessingTask](https://developer.apple.com/documentation/backgroundtasks/bgprocessingtask) · [App Review Guidelines, apartados 2.4.2 y 2.5.4](https://developer.apple.com/app-store/review/guidelines/).
