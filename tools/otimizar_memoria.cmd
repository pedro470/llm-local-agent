@echo off
setlocal
cd /d "%~dp0"

powershell -Command "Start-Process powershell -Verb RunAs -ArgumentList '-ExecutionPolicy Bypass -NoProfile -File \"%~dp0disable_bloat.ps1\"'"
