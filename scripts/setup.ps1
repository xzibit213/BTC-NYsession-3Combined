$ErrorActionPreference = "Stop"
Write-Host "BTC NY Session Quant Trader - Testnet setup" -ForegroundColor Cyan

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python 3.10+ is required. Install it from https://www.python.org/downloads/ and rerun."
}

python -c "import sys; assert sys.version_info >= (3, 10), 'Python 3.10+ is required'"
if (-not (Test-Path .venv)) {
    python -m venv .venv
}

& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -e .
& .\.venv\Scripts\python.exe -m unittest discover -s tests -v
& .\.venv\Scripts\quant-trader.exe setup

Write-Host "`nSetup complete. Edit .env, then run:" -ForegroundColor Green
Write-Host "  .\.venv\Scripts\quant-trader.exe check"
Write-Host "  .\.venv\Scripts\quant-trader.exe dry-run"
