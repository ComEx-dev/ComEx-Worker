[CmdletBinding()]
param(
    [string]$InstallRoot = 'C:\Program Files\ComEx\Worker',
    [string]$ConfigDir = 'C:\ProgramData\ComEx\Worker',
    [string]$Instance = 'default',
    [string]$PythonExe = '',
    [string]$OdbcMsiPath = '',
    [string]$WheelPath = ''
)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an elevated PowerShell session.'
}

if (-not $PythonExe) {
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) { $PythonExe = $cmd.Source }
}
if (-not $PythonExe -or -not (Test-Path $PythonExe)) {
    throw '64-bit Python 3.12-3.14 not found. Pass -PythonExe or install approved Python first.'
}
& $PythonExe -c "import sys; assert (3, 12) <= sys.version_info[:2] < (3, 15), sys.version; assert sys.maxsize -gt 2**32, '64-bit Python required'"
if ($LASTEXITCODE -ne 0) { throw 'Python prerequisite check failed.' }

$drivers = Get-ItemProperty 'HKLM:\SOFTWARE\ODBC\ODBCINST.INI\ODBC Drivers' -ErrorAction SilentlyContinue
$driverNames = if ($drivers) { $drivers.PSObject.Properties.Name } else { @() }
if ($driverNames -notcontains 'ODBC Driver 18 for SQL Server') {
    if (-not $OdbcMsiPath) {
        throw 'Microsoft ODBC Driver 18 for SQL Server is missing. Supply the approved msodbcsql18.msi via -OdbcMsiPath.'
    }
    if (-not (Test-Path $OdbcMsiPath)) { throw "ODBC installer not found: $OdbcMsiPath" }
    $args = @('/i', "`"$OdbcMsiPath`"", '/qn', 'IACCEPTMSODBCSQLLICENSETERMS=YES')
    $msi = Start-Process -FilePath 'msiexec.exe' -ArgumentList $args -Wait -PassThru
    if ($msi.ExitCode -notin @(0, 3010)) { throw "ODBC Driver 18 installation failed with exit code $($msi.ExitCode)." }
    if ($msi.ExitCode -eq 3010) { Write-Warning 'Reboot required to finish ODBC Driver 18 installation.' }
}

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$venv = Join-Path $InstallRoot 'venv'
$InstanceDir = Join-Path $ConfigDir "instances\$Instance"
$configTarget = Join-Path $HOME '.comex\config.yaml'
New-Item -ItemType Directory -Force -Path $InstallRoot, $InstanceDir, (Split-Path $configTarget), (Join-Path $InstanceDir 'state'), (Join-Path $InstanceDir 'queries'), (Join-Path $InstanceDir 'trust'), (Join-Path $InstanceDir 'logs'), (Join-Path $InstanceDir 'credentials') | Out-Null
if (-not (Test-Path (Join-Path $venv 'Scripts\python.exe'))) {
    & $PythonExe -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create the Python virtual environment.' }
}
$venvPython = Join-Path $venv 'Scripts\python.exe'
if ($WheelPath) {
    & $venvPython -m pip install --no-cache-dir --upgrade $WheelPath
} else {
    & $venvPython -m pip install --no-cache-dir --upgrade $repo
}
if ($LASTEXITCODE -ne 0) { throw 'Failed to install comex-worker into the service venv.' }

if (-not (Test-Path $configTarget)) {
    Copy-Item (Join-Path $repo 'config\examples\windows-production.yaml') $configTarget
    Write-Host "Installed example config $configTarget; edit SQL objects, CA and service account before starting."
}
Get-ChildItem (Join-Path $repo 'config\queries\*.yaml') | ForEach-Object {
    $target = Join-Path $InstanceDir "queries\$($_.Name)"
    if (-not (Test-Path $target)) { Copy-Item $_.FullName $target }
}
Write-Host 'Dependencies installed.'
Write-Host "CLI: $(Join-Path $venv 'Scripts\comex-worker.exe') (fixed config: $configTarget)"
