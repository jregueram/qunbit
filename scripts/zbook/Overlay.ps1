param([ValidateSet('Apply','Restore','Check')][string]$Mode='Check')
$ErrorActionPreference='Stop'
$scheme=[regex]::Match((powercfg.exe /getactivescheme | Out-String),'[0-9a-fA-F-]{36}').Value
if (!$scheme -or (Get-CimInstance Win32_ComputerSystem).Model -notlike '*ZBook Studio*G11*') {throw 'Unknown device or plan'}
$base=$scheme
$scheme='ded574b5-45a0-4f42-8737-46345c09c238'
$backup=Join-Path $PSScriptRoot 'overlay-rollback.json'
$goals=[ordered]@{PERFEPP=0;PERFEPP1=0;SOFTPARKLATENCY=10;CPMINCORES=15;CPHEADROOM=50}
function Read-QunbitPlan {
    $data=powercfg.exe /qh $scheme
    if($LASTEXITCODE -ne 0){throw 'Query failed'}
    $lookup=[ordered]@{}
    $key=''
    foreach($line in $data){
        if($line -match 'GUID de subgrupo: ([-a-f0-9]{36})'){$sub=$Matches[1];$key=''}
        if($line -match 'GUID de configuraci.n de energ.a: ([-a-f0-9]{36})'){$setting=$Matches[1];$key=''}
        if($line -match 'Alias de GUID:\s+(\S+)'){$key=$Matches[1]}
        if(($goals.Contains($key) -or $key -in 'BATLEVELCRIT','BATACTIONCRIT','BATLEVELLOW','ESBATTTHRESHOLD') -and $line -match '(alterna|continua) actual:\s+0x([0-9a-f]+)'){
            $which=if($Matches[1] -eq 'alterna'){'AC'}else{'DC'}
            $v=[Convert]::ToInt64($Matches[2],16)
            if(!$lookup.Contains($key)){$lookup[$key]=[ordered]@{sub=$sub;setting=$setting}}
            $lookup[$key][$which]=$v
        }
    }
    foreach($key in $goals.Keys){
        if(!$lookup.Contains($key) -or $null -eq $lookup[$key].AC -or $null -eq $lookup[$key].DC -or !$lookup[$key].sub -or !$lookup[$key].setting){throw "Cannot read $key"}
    }
    $state=Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Power\User\PowerSchemes'
    return [ordered]@{scheme=$scheme;time=(Get-Date -Format o);overlayAC=$state.ActiveOverlayAcPowerScheme;overlayDC=$state.ActiveOverlayDcPowerScheme;items=$lookup}
}
$current=Read-QunbitPlan
if($current.overlayAC -ne $scheme -or $current.overlayDC -ne $scheme){throw 'Unexpected overlay'}
if(!(Test-Path -LiteralPath $backup)){
    if($Mode -eq 'Restore'){throw 'Missing original'}
    $current|ConvertTo-Json -Depth 6|Set-Content -Encoding utf8 -LiteralPath $backup
    powercfg.exe /qh $scheme | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'overlay-original.txt')
}
$original=Get-Content -Raw -LiteralPath $backup|ConvertFrom-Json
if($original.scheme -ne $scheme){throw 'Power plan has changed'}
$changes=0
if($Mode -ne 'Check'){
    foreach($key in $goals.Keys){
        $item=$current.items[$key]
        foreach($src in 'AC','DC'){
            $new=if($Mode -eq 'Restore'){$original.items.$key.$src}else{$goals[$key]}
            if($item[$src] -ne $new){
                $opt=if($src -eq 'AC'){'/setacvalueindex'}else{'/setdcvalueindex'}
                $result=powercfg.exe $opt $scheme $item.sub $item.setting $new
                if($LASTEXITCODE -ne 0){Write-Warning "$key $src $result";continue}
                $changes++
            }
        }
    }
    if($changes){
        powercfg.exe /setactive $base
        if($LASTEXITCODE -ne 0){throw 'Cannot activate plan'}
    }
}
$now=Read-QunbitPlan
$now|ConvertTo-Json -Depth 6|Set-Content -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot ('overlay-'+$Mode+'.json'))
$missed=@()
foreach($k in $now.items.Keys){
    $ac=$now.items[$k].AC
    $dc=$now.items[$k].DC
    "$k AC=$ac DC=$dc"
    foreach($src in 'AC','DC'){
        $target=if($Mode -ne 'Restore' -and $goals.Contains($k)){$goals[$k]}else{$original.items.$k.$src}
        if($now.items[$k][$src] -ne $target){$missed+="$k $src"}
    }
}
"Changed=$changes Pending=$($missed -join ',')"
if($missed.Count){exit 2}
