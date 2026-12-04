$ErrorActionPreference = 'Stop'
$directory = Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) '.tools/inference'
New-Item -ItemType Directory -Force $directory | Out-Null

function Get-VerifiedFile($Name, $Url, $ExpectedDigest) {
    $target = Join-Path $directory $Name
    if (Test-Path -LiteralPath $target) {
        if ((Get-FileHash -LiteralPath $target).Hash -ne $ExpectedDigest) {
            throw "Archivo existente con huella incorrecta: $target"
        }
        return $target
    }
    $temp = Join-Path $directory ([guid]::NewGuid().ToString() + '.part')
    curl.exe --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --max-time 180 --output $temp $Url
    if (($LASTEXITCODE -ne 0) -or ((Get-FileHash -LiteralPath $temp).Hash -ne $ExpectedDigest)) {
        throw "Descarga incompleta o huella incorrecta: $Name"
    }
    Move-Item -LiteralPath $temp -Destination $target
    return $target
}

$modelUrl = 'https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/09816acd5d99df7be770d85ea30822623dab342c/SmolLM2-135M-Instruct-Q4_K_M.gguf'
$model = Get-VerifiedFile 'SmolLM2-135M-Instruct-Q4_K_M.gguf' $modelUrl '2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d'
$url = 'https://github.com/ggml-org/llama.cpp/releases/download/b12931/llama-b12931-bin-win-cpu-x64.zip'
$zip = Get-VerifiedFile 'llama-b12931-bin-win-cpu-x64.zip' $url '721df5b2148d5a9a18df313943395253a9120c9fa94ff31ecf46072d17a1678e'
Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $directory 'llama-b12931') -Force
Write-Output $model
