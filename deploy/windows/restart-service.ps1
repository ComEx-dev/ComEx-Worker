[CmdletBinding()]
param([string]$Instance = 'default', [string]$ServiceName = '', [int]$TimeoutSeconds = 60)
$ErrorActionPreference = 'Stop'
if (-not $ServiceName) { $ServiceName = "ComExWorker-$Instance" }
& (Join-Path $PSScriptRoot 'stop-service.ps1') -Instance $Instance -ServiceName $ServiceName -TimeoutSeconds $TimeoutSeconds
& (Join-Path $PSScriptRoot 'start-service.ps1') -Instance $Instance -ServiceName $ServiceName
