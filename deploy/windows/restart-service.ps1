[CmdletBinding()]
param([string]$ServiceName = 'ComExWorker', [int]$TimeoutSeconds = 60)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'stop-service.ps1') -ServiceName $ServiceName -TimeoutSeconds $TimeoutSeconds
& (Join-Path $PSScriptRoot 'start-service.ps1') -ServiceName $ServiceName
