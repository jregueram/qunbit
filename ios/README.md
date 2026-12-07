# Qunbit para iPhone y iPad

El proyecto abre la misma página HTTPS de cuenta individual que el resto de clientes. El menú de secciones también abre el acceso del administrador. Cada portal aplica su propia sesión y comprueba los permisos en el servidor. El proyecto usa UIKit y WebKit con destino mínimo iOS 17.

En Xcode, abre `Qunbit.xcodeproj`, elige el esquema compartido `Qunbit` y selecciona un simulador de iPhone o iPad. Las pruebas del esquema comprueban el origen permitido y la configuración de segundo plano. La acción **Qunbit iOS** compila, ejecuta pruebas y abre la app en un simulador de iPhone. Las instalaciones físicas y TestFlight requieren la firma del titular. El identificador propuesto es `ch.qunbit.terminal`.

## Aportación voluntaria

En el portal, inicia sesión con una cuenta individual. En el botón **Cómputo**, el titular puede activar o parar la aportación de esa instalación, incluso después de cerrar sesión. El alta manda la cookie de miembro por HTTPS al mismo origen. Las solicitudes posteriores envían una credencial aleatoria de 256 bits guardada en el llavero de ese dispositivo. La ficha identifica la familia iPhone/iPad y un intervalo de núcleos. El móvil no envía nombre personal, número de serie ni correo en los trabajos. La pasarela conoce la cuenta durante el alta y la red sigue viendo los datos de conexión normales.

El único trabajo admitido es resumir hasta 32 rendimientos públicos en puntos básicos. El servidor verifica el resultado antes de contabilizarlo. El dispositivo requiere alimentación externa, temperatura aceptable y conexión sin medir. La modalidad de bajo consumo y la red móvil detienen la aportación. La baja detiene el trabajo local e intenta revocar la credencial en el servidor. Si la conexión falla, conserva la solicitud de baja hasta poder confirmarla.

iOS decide cuándo concede tiempo a BGProcessingTask y puede interrumpirlo. No hay calendario garantizado. Una revisión en dispositivo físico debe verificar la ejecución oportunista, consumo y revocación antes de distribuir la beta. El cliente no incorpora inferencia local de Qwen, autoactualización de APK ni todos los puentes específicos de Android. El proyecto se distribuye inicialmente como código fuente.

## Plataformas oficiales
Qunbit se dirige exclusivamente a iOS (iPhone y iPad compatibles), Android y Windows.
El proyecto Xcode solo admite iphoneos/iphonesimulator; Mac Catalyst y los destinos
Mac y Vision diseñados para iOS quedan desactivados. Un ejecutor macOS es una
herramienta de compilación de iOS, no un producto de escritorio.
La referencia de interfaz y API es el Android 2.0.0-beta.29 (80).
El identificador de app se mantiene estable; la versión iOS es 2.0.0, build 80.

Fuentes: [BGProcessingTask](https://developer.apple.com/documentation/backgroundtasks/bgprocessingtask) · [App Review Guidelines, apartados 2.4.2 y 2.5.4](https://developer.apple.com/app-store/review/guidelines/).

## Compilación y entrega iOS 80
La rama ios-parity-beta80 activa la acción Qunbit iOS. Ejecuta las pruebas
del resumen C y los tests Xcode en el simulador; después compila el destino
genérico de iPhone en ARM64 y conserva un IPA sin firma con su SHA-256
y el commit de procedencia. No se publica automáticamente en App Store.
Un IPA sin firma no puede instalarse por sí solo: necesita un perfil de
aprovisionamiento y una firma de desarrollo autorizados por Apple.
La cuenta personal de Apple puede emplearse para pruebas propias gratuitas,
con renovación periódica del perfil. Esta modalidad no es distribución general.
No se incluyen secretos, datos de cuentas ni certificados de firma.

## Pruebas físicas de aceptación
Dispositivos previstos: iPhone 14 e iPhone 16 Pro Max, con iOS 17 o posterior.
Utilizar la misma versión 80, el mismo origen HTTPS y el mismo procedimiento
de firma autorizado. Registrar versión de iOS y compilación por dispositivo.
Usar cuentas individuales independientes de la cartera del propietario.
Comprobar alta, capital paper personalizado, persistencia, navegación y cierre
de sesión, sin accesos a la administración.
En cada iPhone activar el cómputo mediante consentimiento explícito. Anotar
su identificador aleatorio de aportación y cotejarlo con el panel del HP.
Probar conectado a Wi-Fi y alimentación externa; comparar el primer recibo,
tiempo, trabajos aceptados, espera de cola y los contadores globales.
Verificar que el modo de bajo consumo, la temperatura y la revocación impiden
enviar trabajo no permitido. No garantizar intervalos de segundo plano.
La fase inicial comprueba cálculos numéricos nativos. Inferencia Qwen,
biometría, actualizaciones y paridad completa de todos los puentes requieren
validación adicional. No se declara paridad total por compilar el binario.

## Build 81: misma interfaz que Android 80
El contenedor iOS abre exactamente la raíz HTTPS que utiliza TerminalActivity de Android.
No añade una cabecera UIKit: el portal sirve los mismos HTML, CSS, JavaScript,
fuentes, navegación, formularios y gráficos para cada rol. Una sesión individual
sigue siendo individual; no se concede acceso de propietario. Las pantallas deben
compararse con la misma cuenta, ruta y tema. Los selectores y avisos propios del
sistema operativo pueden diferir. El helper iOS en un mundo WebKit aislado
conecta los controles existentes de aportación con el worker nativo, conserva
el llavero y nunca devuelve la credencial al DOM. No activa inferencia Qwen que
todavía no se ha integrado. La pantalla compartida indica esta limitación y
mantiene el ajuste de tareas por hora, la revocación y una tarea manual limitada.
La compilación ARM64 sin firma es Qunbit-ios-build81-unsigned.ipa. Requiere
validación de Xcode y prueba física de ambos roles y del cómputo real.

## Build 82
El cliente conserva la interfaz compartida de Qunbit y vuelve a comprobar
la disponibilidad de trabajos numéricos cada minuto mientras su escena esté
activa. No inicia trabajos sin consentimiento, carga externa, condiciones
térmicas válidas ni un límite horario positivo. El servidor aplica el límite
por instalación. El segundo plano continúa dependiendo de iOS, no se promete
una frecuencia constante. No se afirma que exista inferencia Qwen local ni
rendimiento medido sin recibos aceptados. La prueba física debe acreditar una
tarea numérica aceptada tras el alta. No contiene claves de firma.

## Build 83 (candidato)
Integra llama.cpp b12986 nativo y el mismo GGUF verificado de Android. Descarga opcional del modelo por Wi-Fi, sin incluirlo en el IPA. CPU, contexto 2048, reserva 64, salida 8, gramática UP/FLAT/DOWN. No se anuncia un modelo antes de una inferencia satisfactoria. CI debe ejecutar la prueba GGUF real y generar un IPA ARM64 que incluya el framework. Requiere el servidor que admita el identificador de runtime iOS. Los pronósticos siguen siendo evidencia pública, no órdenes privadas ni beneficio demostrado.

Dependencias: llama.cpp (MIT), distribución oficial https://github.com/ggml-org/llama.cpp/tree/78ab1ed222410777bc1431254de47f2fae04428f; Qwen2.5-0.5B-Instruct-GGUF (Apache-2.0), https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF. El modelo no se redistribuye en el IPA.
