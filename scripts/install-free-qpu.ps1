$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot)
try {
    function Install-QuantumSdk($directory, $version, $packages) {
        $interpreter = Join-Path $directory 'Scripts/python.exe'
        if (-not (Test-Path -LiteralPath $interpreter)) {
            uv venv --python $version $directory
            if ($LASTEXITCODE) { throw "No se pudo crear $directory" }
        }
        uv pip install --python $interpreter @packages
        if ($LASTEXITCODE) { throw "No se pudo instalar el SDK en $directory" }
    }
    Install-QuantumSdk '.tools/qpu-proveedores' '3.14' @('openquantum-sdk[qiskit]==1.2.3', 'openquantum-sdk-qiskit==1.1.3', 'qiskit==2.6.2')
    Install-QuantumSdk '.tools/qpu-iqm' '3.12' @('iqm-client[qiskit]==37.1.0', 'qiskit==2.1.2')
    Install-QuantumSdk '.tools/qpu-quandela' '3.14' @('perceval-quandela==1.3.2', 'qiskit==2.6.2')
} finally {
    Pop-Location
}
