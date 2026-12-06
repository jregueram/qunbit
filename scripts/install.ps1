param([switch]$SoloAccesoDirecto)
$ErrorActionPreference="Stop"
Push-Location (Split-Path $PSScriptRoot)
try {
    if (-not $SoloAccesoDirecto) {
        uv sync --frozen --extra backup --extra qpu --extra desktop
        if($LASTEXITCODE){exit $LASTEXITCODE}
        & "$PSScriptRoot/install-hybrid.ps1"
        & .\.venv\Scripts\python.exe scripts/prepare-news-es.py
        if($LASTEXITCODE){exit $LASTEXITCODE}
    }
    $projectPath = (Get-Location).Path
    $windowedPython = (Resolve-Path -LiteralPath '.venv/Scripts/pythonw.exe').Path
    $installRegistration = Join-Path $env:LOCALAPPDATA "Qunbit/desktop-install-root.txt"
    [void][IO.Directory]::CreateDirectory((Split-Path $installRegistration))
    [IO.File]::WriteAllText($installRegistration, $projectPath, [Text.UTF8Encoding]::new($false))
    $brandIcon = Join-Path $projectPath '.tools/qunbit-desktop/qunbit.ico'
    & .\.venv\Scripts\python.exe -c "from pathlib import Path; from PIL import Image; import sys; path=Path(sys.argv[1]); path.parent.mkdir(parents=True, exist_ok=True); Image.open('dashboard/qunbit-icon.png').save(path, format='ICO')" $brandIcon
    if($LASTEXITCODE){exit $LASTEXITCODE}
    $desktopFolder = [Environment]::GetFolderPath('DesktopDirectory')
    $startupFolder = [Environment]::GetFolderPath('Startup')
    $links = @(
        (Join-Path $desktopFolder 'Qunbit.lnk')
        (Join-Path $startupFolder 'Qunbit motor.lnk')
    )
    $shell = New-Object -ComObject WScript.Shell
    foreach ($path in $links) {
        $shortcut = $shell.CreateShortcut($path)
        $shortcut.TargetPath = $windowedPython
        $shortcut.Arguments = '"' + (Join-Path $projectPath 'Qunbit.pyw') + '"'
        $shortcut.WorkingDirectory = $projectPath
        $shortcut.Description = 'Confirmar el arranque de Qunbit y abrir el panel del HP'
        $shortcut.IconLocation = $brandIcon + ',0'
        $shortcut.Save()
    }
    if ($SoloAccesoDirecto) { return }
    & .\.venv\Scripts\python.exe -m unittest discover -s tests -v
    exit $LASTEXITCODE
} finally {Pop-Location}
