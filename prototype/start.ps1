$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
python -m pip install -r requirements.txt
Set-Location (Join-Path $PSScriptRoot "backend")
python -m uvicorn main:app --host 127.0.0.1 --port 8080
