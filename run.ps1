$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

foreach ($name in @('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')) {
    $val = [Environment]::GetEnvironmentVariable($name, 'Process')
    if ($val -and $val -match '(?i)(127\.0\.0\.1|localhost|\[::1\]):9(/|$)') {
        Remove-Item "Env:$name" -ErrorAction SilentlyContinue
    }
}

$python = (Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$configJson = & $python -c "import sys,json; sys.path.insert(0,'radar'); import server; print(json.dumps({'host':server.HOST,'port':server.PORT}))"
if ($LASTEXITCODE -ne 0) {
    throw 'Server startup check failed. See the Python error above.'
}
$config = $configJson | ConvertFrom-Json
$connectHost = if ($config.host -eq '0.0.0.0') { '127.0.0.1' } elseif ($config.host -eq '::') { '[::1]' } else { $config.host }
$url = 'http://{0}:{1}' -f $connectHost, $config.port

function Test-RadarReady {
    try {
        $status = Invoke-RestMethod -Uri "$url/api/status" -TimeoutSec 2
        return ($null -ne $status.running -and $null -ne $status.message)
    } catch {
        return $false
    }
}

if (Test-RadarReady) {
    Write-Host "Already running: $url/"
    exit 0
}

$dataDirectory = Join-Path $PSScriptRoot 'data'
New-Item -ItemType Directory -Path $dataDirectory -Force | Out-Null
$stdout = Join-Path $dataDirectory 'server.log'
$stderr = Join-Path $dataDirectory 'server.error.log'
$serverScript = Join-Path $PSScriptRoot 'radar\server.py'
$serverProcess = Start-Process -FilePath $python -ArgumentList @('-u', ('"{0}"' -f $serverScript)) -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru

for ($attempt = 0; $attempt -lt 20; $attempt++) {
    if (Test-RadarReady) {
        Write-Host "Started: $url/ (log: $stdout)"
        exit 0
    }
    if ($serverProcess.HasExited) {
        if (Test-Path -LiteralPath $stderr) {
            Get-Content -LiteralPath $stderr -Tail 30 | Write-Host
        }
        throw "Server exited during startup. See $stderr"
    }
    Start-Sleep -Milliseconds 250
}
throw "Server did not respond at $url/. See $stdout and $stderr"
