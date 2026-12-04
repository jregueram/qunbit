[CmdletBinding()]
param([ValidateRange(1,65535)][int]$Port=8765, [string]$DataDir="data/qunbit-v02")
$ErrorActionPreference="Stop"
Push-Location (Split-Path $PSScriptRoot)
try {
    if (!(Test-Path .venv/Scripts/python.exe)) {throw "Ejecute scripts/install.ps1 para preparar el entorno."}
    & .\.venv\Scripts\python.exe -m backend.server --autonomous-paper --port $Port --data $DataDir
    exit $LASTEXITCODE
} finally {Pop-Location}
