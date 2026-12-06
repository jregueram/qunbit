[CmdletBinding()]
param([string]$ProjectRoot = (Split-Path $PSScriptRoot -Parent))

$root = (Resolve-Path -LiteralPath $ProjectRoot).Path
$python = Join-Path $root ".venv/Scripts/pythonw.exe"
if (!(Test-Path -LiteralPath $python)) {throw "Falta el entorno Python del HP."}
$task = "Qunbit - Correccion local Python paper"
$action = New-ScheduledTaskAction -Execute $python -Argument "-m learning.local_python_cycles" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Hours 3)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -RunLevel Limited -Force | Out-Null
Start-ScheduledTask -TaskName $task
