[CmdletBinding()]
param(
    [string]$Instance = 'default',
    [string]$ConfigPath = '',
    [string]$InstallRoot = 'C:\Program Files\ComEx\Worker',
    [pscredential]$Credential
)

$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = "C:\ProgramData\ComEx\Worker\instances\$Instance\comex-worker.yaml" }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an elevated PowerShell session.'
}
$cli = Join-Path $InstallRoot 'venv\Scripts\comex-worker.exe'
if (-not (Test-Path $cli)) { throw "comex-worker CLI not found at $cli. Run install-deps.ps1 first." }
if (-not (Test-Path $ConfigPath)) { throw "Configuration not found at $ConfigPath." }

& $cli --config $ConfigPath config validate
if ($LASTEXITCODE -ne 0) { throw 'Configuration validation failed.' }
& $cli --config $ConfigPath service preflight
if ($LASTEXITCODE -ne 0) { throw 'Service preflight failed.' }

$raw = Get-Content -Raw -Path $ConfigPath
$match = [regex]::Match($raw, '(?m)^\s*service_account:\s*["'']?([^"''\r\n#]+)')
$account = if ($match.Success) { $match.Groups[1].Value.Trim() } else { $null }
$oldPassword = $env:COMEX_WINDOWS_SERVICE_PASSWORD
try {
    if ($account) {
        if (-not $Credential) {
            $Credential = Get-Credential -UserName $account -Message 'Password for the dedicated ComEx Worker service account'
        }
        if ($Credential.UserName -ne $account) {
            throw "Credential user '$($Credential.UserName)' does not match host.service_account '$account'."
        }
        $env:COMEX_WINDOWS_SERVICE_PASSWORD = $Credential.GetNetworkCredential().Password
    } else {
        Write-Warning 'host.service_account is empty; the service will be installed as LocalSystem. Use a dedicated account for production.'
    }
    & $cli --config $ConfigPath service install
    if ($LASTEXITCODE -ne 0) { throw 'Service installation failed.' }
} finally {
    if ($null -eq $oldPassword) {
        Remove-Item Env:COMEX_WINDOWS_SERVICE_PASSWORD -ErrorAction SilentlyContinue
    } else {
        $env:COMEX_WINDOWS_SERVICE_PASSWORD = $oldPassword
    }
}
& (Join-Path $PSScriptRoot 'status-service.ps1') -Instance $Instance -ConfigPath $ConfigPath -InstallRoot $InstallRoot
