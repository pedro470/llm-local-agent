@echo off
setlocal
cd /d "%~dp0"

REM Localiza o executável pythonw.exe do ambiente virtual local
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "tools\vram_monitor.py"
) else (
    REM Fallback para o pythonw do sistema se o .venv não existir
    start "" pythonw "tools\vram_monitor.py"
)

exit /b 0
