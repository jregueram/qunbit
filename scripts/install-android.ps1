[CmdletBinding()]
param([switch]$Install, [string]$Serial)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    if (-not (Test-Path '.tools/android/build/android-15/aapt2.exe') -or -not (Test-Path '.tools/android/jdk/jdk-17.0.21.1+2/bin/java.exe') -or -not (Test-Path '.tools/android/sdk/android-35/android.jar') -or -not (Test-Path '.tools/android/usb/platform-tools/adb.exe')) {
        python scripts/prepare-android.py
        if ($LASTEXITCODE) { throw 'Falló la preparación del SDK/JDK portable.' }
    }
    python scripts/build-android.py
    if ($LASTEXITCODE) { throw 'Falló la compilación o verificación del APK.' }
    if ($Install) {
        $adb = (Resolve-Path '.tools/android/usb/platform-tools/adb.exe').Path
        $listing = @(& $adb devices -l)
        $devices = @($listing | Where-Object { $_ -match '^\S+\s+(device|unauthorized|offline)\b' })
        if ($Serial) { $devices = @($devices | Where-Object { ($_ -split '\s+')[0] -ceq $Serial }) }
        if ($devices.Count -ne 1) { throw 'Conecta una sola tablet o especifica -Serial según adb devices -l.' }
        $parts = $devices[0] -split '\s+'
        if ($parts[1] -ne 'device') { throw 'Desbloquea la Xiaomi y acepta la autorización de depuración USB para este PC.' }
        $targetId = $parts[0]
        $vendor = (& $adb -s $targetId shell getprop ro.product.manufacturer).Trim()
        $model = (& $adb -s $targetId shell getprop ro.product.model).Trim()
        $device = (& $adb -s $targetId shell getprop ro.product.device).Trim()
        if ($vendor -ne 'Xiaomi' -or ($model -ne 'Xiaomi Pad 6' -and $device -ne 'pipa')) { throw 'El dispositivo autorizado no se identifica como Xiaomi Pad 6.' }
        & $adb -s $targetId install -r dist/qunbit-v1.1-beta-debug.apk
        if ($LASTEXITCODE) { throw 'La instalación no terminó. Revisa la confirmación en la tablet.' }
        & $adb -s $targetId shell am start -W -n ch.investai.terminal/.TerminalActivity
        if ($LASTEXITCODE) { throw 'Falló el arranque en la tablet.' }
    }
} finally { Pop-Location }
