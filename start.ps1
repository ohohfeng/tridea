$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    python dev.py
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
