[CmdletBinding()]
param([string]$ServiceName = 'ComExWorker', [int]$TimeoutSeconds = 60)
$ErrorActionPreference = 'Stop'
$svc = Get-Service -Name $ServiceName -ErrorAction Stop
Stop-Service -Name $ServiceName
$svc.WaitForStatus('Stopped', [TimeSpan]::FromSeconds($TimeoutSeconds))
Get-Service -Name $ServiceName | Format-List Name, Status, StartType
