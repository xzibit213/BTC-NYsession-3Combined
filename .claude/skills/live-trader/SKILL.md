---
name: live-trader
description: >-
  Interactive setup, verification, dry-run testing, live execution, and reporting
  for the BTCUSDT 5m Binance Futures Live Trader Agent. Use this skill whenever
  the user asks to set up, configure API keys, verify, dry-run, start, monitor,
  or inspect reports for the live trader.
---

# Live Trader Agent Skill

Guide the user smoothly from fresh repository clone to verified live forward testing on Binance USD-M Futures (`BTCUSDT` 5m, 13:00–21:00 UTC).

## 1. Environment & Dependency Setup
1. Check whether Python (`python --version` / `py --version`) is installed (3.10+ required).
2. Create or verify `.venv` and install dependencies:
   - Windows PowerShell:
     ```powershell
     python -m venv .venv
     .\.venv\Scripts\pip.exe install -r requirements.txt
     ```
   - macOS / Linux:
     ```bash
     python3 -m venv .venv
     .venv/bin/pip install -r requirements.txt
     ```

## 2. Broker API Key & Environment Wizard
1. Check if `.env` exists. If not, copy `.env.example` to `.env`.
2. Ask the user which Binance environment they want to use:
   - **Testnet (Recommended default)**: `BINANCE_TESTNET=true` via https://testnet.binancefuture.com
   - **Mainnet (Real funds)**: `BINANCE_TESTNET=false` (warn clearly about real-money risk and require explicit confirmation).
3. Guide the user to create/configure their Binance Futures API key:
   - Enable **Futures Trading**
   - Keep **Withdrawals OFF**
   - Add IP restriction or leave unrestricted for local testing
   - Ensure Binance Futures account Position Mode is **One-Way Mode** (not Hedge Mode).
4. Help the user populate `BINANCE_API_KEY` and `BINANCE_API_SECRET` in `.env` (never print or echo secret values in logs or chat).

## 3. Preflight Verification & Dry Run
Run unit tests, live connection check, and an isolated dry run before any real trading:
```bash
# Unit tests (offline)
python -m unittest discover -s tests

# Verify API keys, One-Way mode, 200-candle warmup, and WebSocket stream
python live_trader.py --check

# Full simulated session using Binance new_order_test (no real orders or DB writes)
python live_trader.py --dry-run
```
If `--check` reports Hedge Mode (`dualSidePosition=True`), instruct the user to switch Binance Futures Preferences -> Position Mode -> **One-Way Mode**.

## 4. Running Live & Reporting
- **Recommended start time**: ~12:55 UTC (5 minutes before the 13:00 UTC session).
- **Testnet**:
  ```bash
  python live_trader.py
  ```
- **Mainnet** (only after explicit user confirmation):
  ```bash
  python live_trader.py --confirm-mainnet
  ```
- **Reports** (auto-generated at 21:05 UTC into `reports/`, or run on demand):
  ```bash
  python live_trader.py --report daily
  python live_trader.py --report cumulative
  ```

## 5. Rules & Guardrails
- Do not modify strategy logic or parameters (`BIAS_L`, `TP0.005`, `GRID25_10`) in `live_trader.py` without explicit user approval.
- Reference `docs/live_trader_agent.md` for full strategy specifications.
