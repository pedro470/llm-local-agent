@echo off
setlocal
cd /d "%~dp0"

REM Bancos do OpenCode lidos pelo painel ao vivo (";" separa). O segundo é o do A/B isolado em llm\isolado
REM (XDG_DATA_HOME próprio); se não existir, é ignorado. Vale a sessão ativa mais recente entre os dois.
set "OPENCODE_DB=%USERPROFILE%\.local\share\opencode\opencode.db;C:\Users\plepl\llm\isolado\data\opencode\opencode.db"

REM Localiza o executável pythonw.exe do ambiente virtual local
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "tools\vram_monitor.py"
) else (
    REM Fallback para o pythonw do sistema se o .venv não existir
    start "" pythonw "tools\vram_monitor.py"
)

exit /b 0
