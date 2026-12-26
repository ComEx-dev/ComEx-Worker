[CmdletBinding()]
param([string]$Instance = 'default', [string]$ServiceName = '')

$ErrorActionPreference = 'Stop'
if (-not $ServiceName) { $ServiceName = "ComExWorker-$Instance" }
$svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if (-not $svc) { throw "Service $ServiceName is not installed." }
Set-Service -Name $ServiceName -StartupType Automatic
# Restart after 5s, 15s and 60s; the installation step also sets a reset period.
& sc.exe failure $ServiceName reset= 86400 actions= restart/5000/restart/15000/restart/60000
if ($LASTEXITCODE -ne 0) { Write-Warning 'Recovery actions could not be updated; inspect sc.exe qfailure.' }
Get-Service -Name $ServiceName | Format-List Name, DisplayName, Status, StartType
