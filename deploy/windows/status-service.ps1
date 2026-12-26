[CmdletBinding()]
param(
    [string]$Instance = 'default',
    [string]$ConfigPath = '',
    [string]$InstallRoot = 'C:\Program Files\ComEx\Worker',
    [string]$ServiceName = ''
)

if (-not $ConfigPath) { $ConfigPath = "C:\ProgramData\ComEx\Worker\instances\$Instance\comex-worker.yaml" }
if (-not $ServiceName) { $ServiceName = "ComExWorker-$Instance" }
$svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if (-not $svc) {
    Write-Host "Service $ServiceName is not installed."
    exit 3
}
$svc | Format-List Name, DisplayName, Status, StartType
$cli = Join-Path $InstallRoot 'venv\Scripts\comex-worker.exe'
if ((Test-Path $cli) -and (Test-Path $ConfigPath)) {
    & $cli --config $ConfigPath --json service status
}
