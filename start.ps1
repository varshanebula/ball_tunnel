# Starts the NEBULA Ball & Robot app on port 7000 (separate from NEBULA ECI on 5173/8000).
# First run: installs backend + frontend dependencies and builds the frontend.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

$backend = Join-Path $root "backend"
$frontend = Join-Path $root "frontend"
$py = Join-Path $backend ".venv\Scripts\python.exe"

if (-not (Test-Path $py)) {
    Write-Host "Creating Python venv..."
    python -m venv (Join-Path $backend ".venv")
    & $py -m pip install -r (Join-Path $backend "requirements.txt")
}

if (-not (Test-Path (Join-Path $frontend "dist\index.html"))) {
    Write-Host "Building frontend..."
    Push-Location $frontend
    if (-not (Test-Path "node_modules")) { npm install }
    npm run build
    Pop-Location
}

Push-Location $backend
try { & $py -m app } finally { Pop-Location }
