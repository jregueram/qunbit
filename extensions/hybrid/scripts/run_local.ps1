$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (!(Test-Path ".venv")) {
    py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Instala Python 3.12 para el entorno independiente." }
}
$QunbitExtensionPython = Join-Path (Get-Location) ".venv\Scripts\python.exe"
& $QunbitExtensionPython -m pip install -r requirements.lock
if ($LASTEXITCODE -ne 0) { throw "No se pudieron instalar las dependencias." }
& $QunbitExtensionPython -m pip install --no-deps -e .
if ($LASTEXITCODE -ne 0) { throw "No se pudo instalar la extensión." }
& $QunbitExtensionPython -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw "Las pruebas no han pasado. Revisa la salida." }
$QunbitExtensionRun = "results/demo-" + (Get-Date -Format "yyyyMMdd-HHmmss")
& $QunbitExtensionPython -m qunbit_extension demo --output $QunbitExtensionRun
if ($LASTEXITCODE -ne 0) { throw "La demostración no terminó correctamente." }

