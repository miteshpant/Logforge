# Logforge kill_process for Microsoft Defender for Endpoint (apps/api/integrations/response_endpoint.py).
# Upload it once to the Live Response library (Settings > Endpoints > Live response library). Unless
# "Live Response unsigned script execution" is on (Settings > Endpoints > Advanced features), sign it
# with your code-signing certificate first. Logforge runs it with the process id as its only argument.
param([Parameter(Mandatory = $true)][ValidatePattern('^\d+$')][string]$ProcessId)
$p = Get-Process -Id ([int]$ProcessId) -ErrorAction SilentlyContinue
if (-not $p) { Write-Output "no process $ProcessId"; exit 2 }
$name = $p.ProcessName
Stop-Process -Id ([int]$ProcessId) -Force -ErrorAction Stop
Write-Output "killed $ProcessId ($name)"
