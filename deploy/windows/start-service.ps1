[CmdletBinding()]
param([string]$ServiceName = 'ComExWorker')
$ErrorActionPreference = 'Stop'
Start-Service -Name $ServiceName
Get-Service -Name $ServiceName | Format-List Name, Status, StartType
