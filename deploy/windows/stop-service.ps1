[CmdletBinding()]
param([string]$Instance = 'default', [string]$ServiceName = '', [int]$TimeoutSeconds = 60)
$ErrorActionPreference = 'Stop'
if (-not $ServiceName) { $ServiceName = "ComExWorker-$Instance" }
$svc = Get-Service -Name $ServiceName -ErrorAction Stop
Stop-Service -Name $ServiceName
$svc.WaitForStatus('Stopped', [TimeSpan]::FromSeconds($TimeoutSeconds))
Get-Service -Name $ServiceName | Format-List Name, Status, StartType
