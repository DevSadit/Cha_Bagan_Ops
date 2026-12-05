# Start the API and a separate durable worker. Ctrl+C stops this launch's worker.
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Create .venv and install requirements.txt first.' }
$env:WORKER_MODE = 'external'
$env:INSTANCE_ID = 'api-1'
New-Item -ItemType Directory -Force -Path (Join-Path $projectRoot 'data') | Out-Null
$workerProcess = Start-Process -FilePath $pythonPath -ArgumentList '-m','chabagan.worker.service' -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $projectRoot 'data\worker.out.log') -RedirectStandardError (Join-Path $projectRoot 'data\worker.err.log')
Push-Location $projectRoot
try {
    & $pythonPath -m uvicorn chabagan.api.app:create_app --factory --host 127.0.0.1 --port 8000
} finally {
    if (-not $workerProcess.HasExited) {
        Get-CimInstance Win32_Process -Filter "ParentProcessId = $($workerProcess.Id)" | Where-Object { $_.CommandLine -match 'chabagan.worker.service' } | ForEach-Object { Stop-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }
        Stop-Process -InputObject $workerProcess -ErrorAction SilentlyContinue
    }
    Pop-Location
}
