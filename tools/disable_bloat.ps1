# Script de Otimização e Remoção de Bloat de Fundo para LLMs Locais
Write-Host "Desativando SysMain (Superfetch)..." -ForegroundColor Cyan
Stop-Service -Name SysMain -Force -ErrorAction SilentlyContinue
Set-Service -Name SysMain -StartupType Disabled -ErrorAction SilentlyContinue

Write-Host "Desativando Telemetria (DiagTrack)..." -ForegroundColor Cyan
Stop-Service -Name DiagTrack -Force -ErrorAction SilentlyContinue
Set-Service -Name DiagTrack -StartupType Disabled -ErrorAction SilentlyContinue

Write-Host "Desativando Vínculo ao Celular (CDPSvc)..." -ForegroundColor Cyan
Stop-Service -Name CDPSvc -Force -ErrorAction SilentlyContinue
Set-Service -Name CDPSvc -StartupType Disabled -ErrorAction SilentlyContinue

Write-Host "Encerrando processos de bloat em segundo plano..." -ForegroundColor Cyan
Get-Process -Name "PhoneExperienceHost", "CrossDeviceService", "AMDChat" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

Write-Host "Otimização concluída com sucesso!" -ForegroundColor Green
Start-Sleep -Seconds 1
