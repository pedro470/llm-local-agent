@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "tools\bench_monitor.py" %*
) else (
    start "" pythonw "tools\bench_monitor.py" %*
)

exit /b 0
