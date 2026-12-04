# Start the platform API + UI on http://localhost:8000  (Windows PowerShell)
$env:INSTANCE_ID = if ($env:INSTANCE_ID) { $env:INSTANCE_ID } else { "api-1" }
& "$PSScriptRoot\..\.venv\Scripts\python.exe" -m uvicorn chabagan.api.app:create_app --factory --host 127.0.0.1 --port 8000
