[CmdletBinding()]
param([Parameter(Mandatory)][uri]$Origin, [switch]$InstallTablet)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    if (!$Origin.IsAbsoluteUri -or $Origin.Scheme -ne 'https' -or $Origin.UserInfo -or
        $Origin.Query -or $Origin.Fragment -or $Origin.AbsolutePath -ne '/') {
        throw 'Indica el origen HTTPS público del servidor.'
    }
    $endpoint = $Origin.GetLeftPart([UriPartial]::Authority)
    $info = Invoke-RestMethod -Uri "$endpoint/api/config" -TimeoutSec 10 -MaximumRedirection 0
    if ($info.origin -cne $endpoint -or $info.mode -cne 'paper' -or
        $info.version -cne '1.1.0-beta.1' -or $info.service_pending -ne $false -or
        !($info.owner_exists -or $info.registration_available -or $info.google_available)) {
        throw 'El servidor no ha confirmado el origen, el modo paper y el acceso a la cuenta.'
    }
    & python scripts/build-android.py --origin $endpoint
    if ($LASTEXITCODE) {throw 'No se pudo generar el cliente Android para este origen.'}
    [IO.File]::WriteAllText((Join-Path $PWD 'config/public-origin.txt'), $endpoint, [Text.Encoding]::ASCII)
    if ($InstallTablet) {
        $oldTarget=$env:QUNBIT_PUBLIC_ORIGIN
        try {
            $env:QUNBIT_PUBLIC_ORIGIN=$endpoint
            & .\scripts\install-android.ps1 -Install
            if ($LASTEXITCODE) {throw 'No se pudo instalar la actualización de la tablet.'}
        } finally { $env:QUNBIT_PUBLIC_ORIGIN=$oldTarget }
    }
    Write-Output "PC y APK configurados para $endpoint."
} finally { Pop-Location }