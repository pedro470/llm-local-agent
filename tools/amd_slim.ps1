# Enxuga o Adrenalin: encerra interface/overlay/gravação e tira o autostart deles.
# Mantém o driver, o AMD External Events Utility (eventos de tela/hotkeys) e o
# AMD Crash Defender (recuperação de TDR). Precisa de PowerShell como administrador.
#   Enxugar:  powershell -ExecutionPolicy Bypass -File tools\amd_slim.ps1
#   Desfazer: powershell -ExecutionPolicy Bypass -File tools\amd_slim.ps1 -Undo
param([switch]$Undo)

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Write-Host "Rode como administrador." -ForegroundColor Red; exit 1 }

# StartCN = interface (RadeonSoftware/cncmd); StartDVR = gravação/overlay (AMDRSServ, AMDRSSrcExt, amdow);
# AMDRyzenMasterSDKTask = CPUMetricsServer (métricas de CPU para o overlay).
$tasks = 'StartCN', 'StartDVR', 'AMDRyzenMasterSDKTask'

if ($Undo) {
  foreach ($t in $tasks) { Enable-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue | Out-Null; "reativada: $t" }
  Start-Process "C:\Program Files\AMD\CNext\CNext\RadeonSoftware.exe"
  "Pronto. O Adrenalin volta a subir no logon."
  exit 0
}

foreach ($t in $tasks) {
  try { Disable-ScheduledTask -TaskName $t -ErrorAction Stop | Out-Null; "desativada: $t" }
  catch { "FALHOU tarefa $t -> $($_.Exception.Message)" }
}

$procs = 'cncmd', 'RadeonSoftware', 'AMDRSSrcExt', 'amdow', 'AMDRSServ', 'CPUMetricsServer'
foreach ($n in $procs) {
  Get-Process -Name $n -ErrorAction SilentlyContinue | ForEach-Object {
    try { $_ | Stop-Process -Force -ErrorAction Stop; "parado: $n ($($_.Id))" }
    catch { "FALHOU $n -> $($_.Exception.Message)" }
  }
}
"Pronto. Para abrir o Adrenalin quando quiser: menu Iniciar > AMD Software (sobe sem o overlay se a gravação ficar desligada nele)."
