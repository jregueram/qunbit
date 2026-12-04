[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$name = 'Qunbit prueba ' + [guid]::NewGuid().ToString('N')
$temp = Join-Path ([IO.Path]::GetTempPath()) $name
function Wait-Until([scriptblock]$condition) {
    $end = (Get-Date).AddSeconds(30)
    while (!( & $condition )) {
        if ((Get-Date) -gt $end) { throw 'Tiempo agotado verificando el programador de Windows' }
        Start-Sleep -Milliseconds 250
    }
}
try {
    [void](New-Item -ItemType Directory -Path "$temp/learning","$temp/.venv/Scripts")
    $runtime = (Get-Command python.exe).Source
    & $runtime -m venv --without-pip "$temp/.venv"
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo crear el entorno aislado' }
    @"
import pathlib, time
path = pathlib.Path('runs.txt')
count = int(path.read_text()) + 1 if path.exists() else 1
path.write_text(str(count))
time.sleep(2)
raise SystemExit(17 if count == 1 else 0)
"@ | Set-Content "$temp/learning/autonomous_optimizer.py" -Encoding utf8
    & (Join-Path $root 'scripts/install_optimizer_task.ps1') -Project $temp -TaskName $name
    Start-ScheduledTask -TaskName $name
    Wait-Until { Test-Path "$temp/runs.txt" }
    Start-ScheduledTask -TaskName $name
    Wait-Until { (Get-ScheduledTaskInfo -TaskName $name).LastTaskResult -eq 17 }
    if ((Get-Content "$temp/runs.txt") -ne '1') { throw 'Se solaparon dos ciclos' }
    Start-ScheduledTask -TaskName $name
    Wait-Until { (Get-Content "$temp/runs.txt") -eq '2' -and (Get-ScheduledTaskInfo -TaskName $name).LastTaskResult -eq 0 }
    Write-Output 'Verificada la repetición cada 30 minutos, exclusión de una segunda instancia y recuperación tras un fallo.'
} finally {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $name -Confirm:$false }
    $resolvedTemp = [IO.Path]::GetFullPath($temp)
    $expectedRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
    if ([IO.Path]::GetDirectoryName($resolvedTemp) -eq $expectedRoot -and [IO.Path]::GetFileName($resolvedTemp) -eq $name -and (Test-Path -LiteralPath $resolvedTemp)) {
        Remove-Item -LiteralPath $resolvedTemp -Recurse -Force
    }
}
