@echo off
cd /d "%~dp0"
if not "%~1"=="" goto consola
if exist ".venv\Scripts\pythonw.exe" (
  start "" ".venv\Scripts\pythonw.exe" -m engines.quantum.setup_window
  exit /b
)
:consola
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m engines.quantum.setup_free %*
) else (
  py -3.14 -m engines.quantum.setup_free %*
)
pause
