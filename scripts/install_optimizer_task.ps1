[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$Project = (Split-Path -Parent $PSScriptRoot),
    [string]$TaskName = 'Qunbit - Aprendizaje local'
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $Project).Path
$python = Join-Path $root '.venv\Scripts\python.exe'
$module = Join-Path $root 'learning\autonomous_optimizer.py'
if (!(Test-Path -LiteralPath $python -PathType Leaf) -or !(Test-Path -LiteralPath $module -PathType Leaf)) {
    throw 'Falta el motor instalado o el optimizador en la carpeta de producción.'
}
$action = New-ScheduledTaskAction -Execute $python -Argument '-m learning.autonomous_optimizer' -WorkingDirectory $root
$now = Get-Date
$next = $now.Date.AddMinutes(30 * ([math]::Floor($now.TimeOfDay.TotalMinutes / 30) + 1))
$trigger = New-ScheduledTaskTrigger -Once -At $next -RepetitionInterval (New-TimeSpan -Minutes 30)
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5)
if ($PSCmdlet.ShouldProcess($TaskName,'Registrar el ciclo de aprendizaje cada 30 minutos')) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Evaluación local de Qunbit en paper cada 30 minutos.' -Force | Out-Null
    $registered = Get-ScheduledTask -TaskName $TaskName
    if ($registered.Triggers[0].Repetition.Interval -ne 'PT30M' -or
        $registered.Actions[0].Execute -ne $python -or $registered.Actions[0].WorkingDirectory -ne $root -or
        $registered.Actions[0].Arguments -ne '-m learning.autonomous_optimizer' -or $registered.Settings.MultipleInstances -ne 'IgnoreNew') {
        throw 'El registro de la tarea no coincide con la configuración solicitada.'
    }
    Get-ScheduledTaskInfo -TaskName $TaskName | Select-Object TaskName, LastTaskResult, NextRunTime
}
