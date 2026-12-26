[CmdletBinding()]
param(
    [string]$Instance = 'default',
    [string]$ConfigPath = '',
    [string]$InstallRoot = 'C:\Program Files\ComEx\Worker',
    [string]$BackupDir = '',
    [string]$ArtifactDir = '',
    [switch]$NoStart
)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an elevated PowerShell session.'
}
if (-not $ConfigPath) { $ConfigPath = "C:\ProgramData\ComEx\Worker\instances\$Instance\comex-worker.yaml" }
$cli = Join-Path $InstallRoot 'venv\Scripts\comex-worker.exe'
if (-not (Test-Path $cli)) { throw "comex-worker CLI not found at $cli. Run install-deps.ps1 first." }
if (-not (Test-Path $ConfigPath)) { throw "Configuration not found at $ConfigPath." }
$arguments = @('--config', $ConfigPath, 'service', 'upgrade')
if ($BackupDir) { $arguments += @('--backup-dir', $BackupDir) }
if ($ArtifactDir) { $arguments += @('--artifact-dir', $ArtifactDir) }
if ($NoStart) { $arguments += '--no-start' }
& $cli @arguments
if ($LASTEXITCODE -ne 0) { throw 'Service upgrade failed.' }
& (Join-Path $PSScriptRoot 'status-service.ps1') -Instance $Instance -ConfigPath $ConfigPath -InstallRoot $InstallRoot
