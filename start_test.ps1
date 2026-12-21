$ErrorActionPreference = 'Stop'
$testRoot = $PSScriptRoot
$pythonRuntime = Join-Path $testRoot '.venv/Scripts/python.exe'
$logRoot = Join-Path $testRoot 'logs'
New-Item -ItemType Directory -Force $logRoot | Out-Null
$probe = New-Object System.Net.Sockets.TcpClient
try { $probe.Connect('127.0.0.1', 8001) } catch { }
if ($probe.Connected) {
    $probe.Dispose()
    Write-Output 'Port 8001 already listening; no duplicate process started.'
    exit 0
}
$probe.Dispose()
$process = Start-Process -FilePath $pythonRuntime -ArgumentList @('run_test.py') -WorkingDirectory $testRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logRoot 'test-server.out.log') -RedirectStandardError (Join-Path $logRoot 'test-server.err.log') -PassThru
$process.Id | Set-Content (Join-Path $logRoot 'test-launcher.pid')
Write-Output 'Local test URL: http://127.0.0.1:8001'
