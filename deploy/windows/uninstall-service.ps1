[CmdletBinding()]
param(
    [string]$Instance = 'default',
    [string]$ConfigPath = '',
    [string]$InstallRoot = 'C:\Program Files\ComEx\Worker'
)

$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = "C:\ProgramData\ComEx\Worker\instances\$Instance\comex-worker.yaml" }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an elevated PowerShell session.'
}
$cli = Join-Path $InstallRoot 'venv\Scripts\comex-worker.exe'
if (-not (Test-Path $cli)) { throw "comex-worker CLI not found at $cli." }
& $cli --config $ConfigPath service uninstall
if ($LASTEXITCODE -ne 0) { throw 'Service removal failed.' }
