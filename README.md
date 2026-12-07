# BTCUSDT 5m Live Trader Agent

An AI-agent-ready live forward-testing trader for **Binance USD-M Futures** (`BTCUSDT`, `5m` timeframe), running **3 parallel quantitative strategies** during the **13:00–21:00 UTC** New York session (7 days/week) with SQLite logging, CSV/HTML daily reports, and built-in onboarding for **Antigravity** and **Claude Code**.

---

## Features

- **Agent-First IDE Integration**: Includes workspace rules, skills, and subagent definitions (`AGENTS.md`, `CLAUDE.md`, `.agents/skills/live-trader/`, `.claude/`) so opening this repo in **Antigravity** or **Claude Code** automatically gives you an interactive setup & operations assistant.
- **3 Parallel Strategies** (independent paper balance tracking + real Binance Futures market orders):
  - **`BIAS_L`** (`13:00–16:00 UTC`, `$120/unit`): First-hour long bias, 50% position reduction on opposite candle color, flip on same-color continuation.
  - **`TP0.005`** (`13:00–21:00 UTC`, `$150/unit`): Candle-color directional entry, 50% reduction on color change, 50 bps take-profit.
  - **`GRID25_10`** (`13:00–21:00 UTC`, `$110/unit`): Directional logic + grid averaging every 25 bps adverse move (up to 10 levels / max 10 units).
- **Automatic 200-Candle Warmup**: Backfills the latest 200 closed `5m` klines via REST at startup (`EMA200`, `ATR14`, `Donchian20`) so indicators are immediately ready before the `13:00 UTC` session.
- **Safe by Default**: Defaults to **Binance Futures Testnet** (`BINANCE_TESTNET=true`). Mainnet requires both `BINANCE_TESTNET=false` in `.env` and `--confirm-mainnet` on the CLI.
- **Built-In Preflight & Dry Run**: `--check` verifies keys, One-Way position mode, warmup, and WebSocket stream; `--dry-run` simulates a full session using Binance's `new_order_test` endpoint without touching your live database or placing real orders.
- **Reporting**: Logs `trades`, `equity`, and `candles` to SQLite (`live_trades.db`), generates daily CSV + HTML reports at `21:05 UTC` in `reports/`, and supports on-demand `--report daily` / `--report cumulative`.

---

## Repository Structure

```text
.
├── .agents/skills/live-trader/SKILL.md   # Antigravity agent skill
├── .claude/
│   ├── agents/live-trader.md             # Claude Code subagent
│   └── skills/live-trader/SKILL.md       # Claude Code skill
├── docs/live_trader_agent.md             # Full trading strategy specification
├── tests/test_live_trader.py             # Offline unit & sizing tests
├── .env.example                          # API key & environment template
├── .gitignore                            # Keeps .env, .venv, logs, DB & reports private
├── AGENTS.md                             # Antigravity workspace instructions
├── CLAUDE.md                             # Claude Code workspace instructions
├── README.md                             # This file
├── live_trader.py                        # Main trader + CLI (--check, --dry-run, --report)
└── requirements.txt                      # Python dependencies
```

---

## Quickstart (Using Antigravity or Claude Code)

1. Clone this repository and open the folder in **Antigravity** or **Claude Code**:
   ```bash
   git clone <your-repo-url>
   cd <repo-folder>
   ```
2. Ask the IDE agent:
   > *"Help me set up the live trader with my Binance API keys and run a dry run."*
3. The agent will automatically:
   - Check Python 3.10+ and install `requirements.txt` inside `.venv`
   - Walk you through creating `.env` (Testnet vs Mainnet, required API permissions, One-Way Mode)
   - Run unit tests, `python live_trader.py --check`, and `python live_trader.py --dry-run`
   - Help you launch and monitor the `13:00–21:00 UTC` session

---

## Manual Setup & Usage

### 1. Prerequisites
- Python **3.10+**
- A **Binance Futures Testnet** account at https://testnet.binancefuture.com (recommended for forward testing)
  - API Key permissions: **Futures Trading ON**, **Withdrawals OFF**
  - Binance Futures Position Mode: **One-Way Mode** (`dualSidePosition: false`)

### 2. Install Dependencies
**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

**macOS / Linux:**
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 3. Configure `.env`
Copy `.env.example` to `.env` and fill in your keys:
```env
BINANCE_API_KEY=your_binance_futures_api_key_here
BINANCE_API_SECRET=your_binance_futures_api_secret_here
BINANCE_TESTNET=true
```
> **Never commit `.env`** — it is excluded by `.gitignore`.

### 4. Verify & Dry Run
```bash
# Run offline unit tests
python -m unittest discover -s tests

# Check API keys, One-Way position mode, 200-candle warmup, and WebSocket stream
python live_trader.py --check

# Run an isolated simulated session via Binance new_order_test (no real orders or DB writes)
python live_trader.py --dry-run
```

### 5. Run Live Trader
Start ~5 minutes before the session (`~12:55 UTC`):
```bash
# Testnet (BINANCE_TESTNET=true)
python live_trader.py

# Mainnet (requires BINANCE_TESTNET=false in .env + explicit confirmation flag)
python live_trader.py --confirm-mainnet
```
Stop gracefully anytime with `Ctrl+C`.

### 6. View Reports
```bash
python live_trader.py --report daily
python live_trader.py --report cumulative
```

---

## Disclaimer

This software is provided for educational and forward-testing purposes. Always validate on **Binance Futures Testnet** before considering live deployment. Futures trading carries substantial risk of loss.
