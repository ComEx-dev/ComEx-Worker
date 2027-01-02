[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$CertificatePath,
    [Parameter(Mandatory = $true)][string]$Thumbprint,
    [string]$BundleTarget = 'C:\ProgramData\ComEx\Worker\trust\approved-ca-bundle.pem'
)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an elevated PowerShell session.'
}
$expected = ($Thumbprint -replace '\s', '').ToUpperInvariant()
$resolved = (Resolve-Path $CertificatePath).Path
$cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($resolved)
if ($cert.Thumbprint.ToUpperInvariant() -ne $expected) {
    throw "Certificate thumbprint mismatch. Expected $expected but file has $($cert.Thumbprint)."
}
Write-Host "Subject: $($cert.Subject)"
Write-Host "Issuer:  $($cert.Issuer)"
Write-Host "Thumb:   $($cert.Thumbprint)"
Write-Host "Valid:   $($cert.NotBefore) .. $($cert.NotAfter)"

$store = [System.Security.Cryptography.X509Certificates.X509Store]::new('Root', 'LocalMachine')
$store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadWrite)
try {
    $store.Add($cert)
} finally {
    $store.Close()
}
$targetDir = Split-Path -Parent $BundleTarget
if (-not (Test-Path $targetDir)) { New-Item -ItemType Directory -Force -Path $targetDir | Out-Null }
Copy-Item -Path $resolved -Destination $BundleTarget -Force
Write-Host "Installed certificate into LocalMachine\Root and copied bundle to $BundleTarget."
Write-Host 'Set conductor.ca_bundle to this path (or SSL_CERT_FILE) for HTTPS trust; ODBC Driver 18 uses the Windows certificate store.'
Write-Host 'Never disable HTTP TLS verification. SQL TrustServerCertificate=yes is permitted only via an explicit per-resource trust_server_certificate: true opt-in as a temporary stopgap; remove it once the DKSH-issued SQL Server certificate is installed (ADR-0012). Restart the ComExWorker service.'
