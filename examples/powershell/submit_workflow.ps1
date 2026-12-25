[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$WorkflowName,
    [Parameter(Mandatory = $true)][string]$PayloadFile,
    [string]$BaseUrl = $env:CONDUCTOR_CONTROL_URL,
    [string]$CorrelationId = ''
)

$ErrorActionPreference = 'Stop'
if (-not $BaseUrl) { throw 'Set CONDUCTOR_CONTROL_URL or pass -BaseUrl.' }
$username = $env:CONDUCTOR_USERNAME
if (-not $username) { throw 'Set CONDUCTOR_USERNAME.' }
$payload = Get-Content -Raw -Path $PayloadFile | ConvertFrom-Json
if (-not $CorrelationId) {
    if ($payload.PSObject.Properties.Name -contains 'request_id') {
        $CorrelationId = [string]$payload.request_id
    } else {
        $CorrelationId = [guid]::NewGuid().ToString()
    }
}
$credential = Get-Credential -UserName $username -Message 'Conductor control identity'
$pair = "${username}:$($credential.GetNetworkCredential().Password)"
$headers = @{
    Authorization = 'Basic ' + [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes($pair))
}
$uri = "$($BaseUrl.TrimEnd('/'))/workflow/$WorkflowName?version=1&correlationId=$CorrelationId"
try {
    $response = Invoke-RestMethod -Method Post -Uri $uri -Headers $headers `
        -ContentType 'application/json' -Body ($payload | ConvertTo-Json -Depth 20) -MaximumRedirection 0
    Write-Output $response
} finally {
    Remove-Variable pair, credential -ErrorAction SilentlyContinue
}
