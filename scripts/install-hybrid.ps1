$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot)
try {
    $interpreter = '.venv-hybrid/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $interpreter)) {
        uv venv --python 3.12 .venv-hybrid
        if ($LASTEXITCODE) { throw 'No se pudo crear el entorno científico.' }
    }
    & $interpreter -I -c "import sys; sys.exit(sys.version_info[:2] != (3,12))"
    if ($LASTEXITCODE) { throw 'El entorno científico existente necesita Python 3.12.' }
    uv pip install --python $interpreter -r extensions/hybrid/requirements.lock
    if ($LASTEXITCODE) { throw 'Error al instalar las dependencias científicas.' }
    uv pip check --python $interpreter
    if ($LASTEXITCODE) { throw 'Las dependencias científicas son incompatibles.' }
    $points = @(0..59 | ForEach-Object { ,@((1700000000 + (60 * $_)), (100 + 0.01 * $_)) })
    $request = @{symbol='INSTALL'; points=$points} | ConvertTo-Json -Compress -Depth 4
    $result = $request | & $interpreter -I extensions/hybrid/forecast_worker.py
    if ($LASTEXITCODE) { throw 'Falló la prueba del analizador local.' }
    $forecast = ($result | ConvertFrom-Json).forecast
    if ($forecast.training_samples -ne 38 -or $null -eq $forecast.quantum_feature_prediction) {
        throw 'El analizador devolvió una respuesta inesperada.'
    }
    Write-Output 'Entorno híbrido verificado con una serie de control y 38 etiquetas maduras.'
} finally { Pop-Location }

