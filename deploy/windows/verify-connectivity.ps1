[CmdletBinding()]
param(
    [string]$Instance = 'default',
    [string]$ConfigPath = '',
    [string]$InstallRoot = 'C:\Program Files\ComEx\Worker',
    [string]$CliPath = '',
    [pscredential]$Credential,
    [string]$OutputFile = ''
)

$ErrorActionPreference = 'Stop'
if (-not $ConfigPath) { $ConfigPath = "C:\ProgramData\ComEx\Worker\instances\$Instance\comex-worker.yaml" }
if (-not $CliPath) { $CliPath = Join-Path $InstallRoot 'venv\Scripts\comex-worker.exe' }
if (-not (Test-Path $CliPath)) { throw "comex-worker CLI not found at $CliPath." }
if (-not (Test-Path $ConfigPath)) { throw "Configuration not found at $ConfigPath." }

if ($Credential) {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Running verification as another account registers a temporary scheduled task and needs elevation.'
    }
    $resultFile = Join-Path $env:TEMP ("comex-doctor-" + [guid]::NewGuid().ToString('N') + ".json")
    $taskName = "ComexWorkerDoctor-" + [guid]::NewGuid().ToString('N')
    $arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$PSCommandPath`" -ConfigPath `"$ConfigPath`" -CliPath `"$CliPath`" -OutputFile `"$resultFile`""
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(5))
    try {
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
            -User $Credential.UserName -Password $Credential.GetNetworkCredential().Password `
            -RunLevel Limited -Force | Out-Null
        Start-ScheduledTask -TaskName $taskName
        do {
            Start-Sleep -Milliseconds 500
            $state = (Get-ScheduledTask -TaskName $taskName).State
        } while ($state -eq 'Running')
        if (-not (Test-Path $resultFile)) { throw 'Service-account verification produced no output.' }
        $raw = Get-Content -Raw $resultFile
        $raw
        $json = $raw | ConvertFrom-Json
        if ($json.ok -ne $true -or -not $json.data.healthy) { exit 1 } else { exit 0 }
    } finally {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
        Remove-Item -Path $resultFile -ErrorAction SilentlyContinue
    }
}

if ($OutputFile) {
    & $CliPath --config $ConfigPath --json doctor *> $OutputFile
    $code = $LASTEXITCODE
    Get-Content -Raw $OutputFile
    exit $code
}
& $CliPath --config $ConfigPath doctor
exit $LASTEXITCODE
