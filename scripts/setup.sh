#!/usr/bin/env sh
set -eu

echo "BTC NY Session Quant Trader - Testnet setup"
command -v python3 >/dev/null 2>&1 || {
  echo "Python 3.10+ is required: https://www.python.org/downloads/" >&2
  exit 1
}
python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ is required"'
[ -d .venv ] || python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/quant-trader setup

echo ""
echo "Setup complete. Edit .env, then run:"
echo "  .venv/bin/quant-trader check"
echo "  .venv/bin/quant-trader dry-run"
