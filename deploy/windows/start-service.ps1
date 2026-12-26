[CmdletBinding()]
param([string]$Instance = 'default', [string]$ServiceName = '')
$ErrorActionPreference = 'Stop'
if (-not $ServiceName) { $ServiceName = "ComExWorker-$Instance" }
Start-Service -Name $ServiceName
Get-Service -Name $ServiceName | Format-List Name, Status, StartType
