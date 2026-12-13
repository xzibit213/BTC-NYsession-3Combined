# BTC NY Session — Multi-Asset Quant Trader

A research and **Binance USD-M Futures Testnet-only** trading system for three baseline strategies, 15 perpetual contracts, broker-audited accounting, realistic backtesting, and walk-forward research.

> **Safety:** Mainnet is disabled. No strategy has been promoted based on research results. Testnet performance does not establish profitability or justify real-money trading.

## What is new

- **15 contracts, five per strategy**, with no symbol overlap inside a session.
- Reproducible seeded assignment rotation with persistent assignment hashes.
- Existing `BIAS_L`, `TP0.005`, and `GRID25_10` baseline signal logic preserved for research.
- Event-driven backtesting with next-bar-open fills, fees, adverse slippage, funding, liquidity limits, and leverage caps.
- Broker fills, commissions, funding, balances, and positions used for live accounting.
- Three fixed **$1,000 paper sub-ledgers**, explicitly separated from actual Binance account equity.
- Independent **+$5 net daily target per strategy**, without a shadow simulation.
- No strategy-level loss stops; operational protections include a **10% portfolio daily disaster stop**, **3× gross-leverage cap**, stale-data halt, and reconciliation checks.
- Anchored walk-forward research, untouched holdout, cost stress, block-bootstrap intervals, and Deflated Sharpe diagnostics.
- Safe installer, guided setup, offline tests, and one consistent `quant-trader` command.

## Quickstart

### Requirements

- Python **3.10+**
- A Binance Futures **Testnet** account: <https://testnet.binancefuture.com>
- Testnet API key with **Futures Trading ON** and **Withdrawals OFF**
- Binance Futures **One-Way Mode** (`dualSidePosition=false`)

### Automated setup — Windows PowerShell

```powershell
git clone https://github.com/xzibit213/BTC-NYsession-3Combined.git
cd BTC-NYsession-3Combined
powershell -ExecutionPolicy Bypass -File scripts/setup.ps1
```

### Automated setup — macOS/Linux

```bash
git clone https://github.com/xzibit213/BTC-NYsession-3Combined.git
cd BTC-NYsession-3Combined
sh scripts/setup.sh
```

The setup script creates `.venv`, installs the package in editable mode, runs offline tests, and creates safe local templates. It does **not** place orders.

### Manual setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\python -m pip install -e .
# macOS/Linux: .venv/bin/python -m pip install -e .

# Run from the repository root so local config and .env are found.
quant-trader setup
```

If your shell does not expose the command, use `python -m quant_trader` with the virtual environment's Python.

## Configure and verify Testnet

1. Edit `.env`:

   ```dotenv
   BINANCE_API_KEY=your_testnet_key
   BINANCE_API_SECRET=your_testnet_secret
   BINANCE_TESTNET=true
   ```

2. Validate credentials, account mode, server time, and all 15 contracts:

   ```bash
   quant-trader check
   ```

3. Validate order requests through Binance `new_order_test`—this does not create positions:

   ```bash
   quant-trader dry-run
   ```

Never commit `.env`. Logs, databases, downloaded data, and generated reports are ignored by Git.

## Research workflow

### 1. Download public historical data

```bash
quant-trader download --start 2023-01-01
```

Public klines and funding rates are cached under `data/`. Large first downloads can take time. Existing caches are updated incrementally and gaps are reported rather than forward-filled.

### 2. Run the baseline backtest

```bash
quant-trader backtest --start 2023-01-01 --output backtest_results
```

For a shorter smoke test:

```bash
quant-trader backtest --start 2026-01-01 --end 2026-02-01 --output backtest_results/smoke
```

### 3. Stress execution costs

```bash
quant-trader backtest --start 2023-01-01 --stress
```

This runs 1×, 2×, and 3× the configured fee/slippage assumptions. Defaults are 5 bps commission and 1 bp adverse slippage per fill.

### 4. Run walk-forward research

```bash
quant-trader research --start 2023-01-01 --train 180 --test 60 --holdout 90 --output research_results
```

Research evaluates baseline, overlay ablation, momentum, mean-reversion, EMA-filter, and time-exit variants. **No variant is automatically promoted to live trading.** Multiple folds and variants can require substantial runtime.

Key outputs:

- `research_results/research_summary.json`
- `research_results/walk_forward_oos_equity.csv`
- `research_results/trials.json`

## Testnet live operation

### Signal-only mode

```bash
quant-trader live --confirm-testnet
```

No market orders are placed. This mode validates data, assignments, signals, and reconciliation.

### Order-enabled Testnet mode

```bash
quant-trader live --confirm-testnet --enable-orders
```

Both flags are intentional. This mode places **Testnet market orders** and flattens positions for session exits, daily targets, disaster stops, or operator shutdown. It does not use real funds and cannot enable Mainnet.

The legacy `live_trader.py` is retained for reference. New installations should use only the `quant-trader` CLI.

## Universe and rotation

The fixed, ordered universe is:

```text
BTCUSDT ETHUSDT BNBUSDT XRPUSDT SOLUSDT
DOGEUSDT ADAUSDT TRXUSDT LINKUSDT AVAXUSDT
BCHUSDT LTCUSDT DOTUSDT NEARUSDT UNIUSDT
```

For each UTC date, SHA256-based deterministic shuffling with seed `42` deals five unique contracts to each strategy. Assignments are persisted before trading and cannot silently change mid-session.

A fixed present-day universe has selection/survivorship risk. Backtests do not claim a point-in-time top-volume universe.

## Accounting and reports

Binance supplies actual fills, commissions, funding, account equity, and positions. Three internal ledgers start at exactly $1,000 each; these are paper allocations, not claims about the broker balance.

```bash
quant-trader report --type daily
quant-trader report --type cumulative
quant-trader report --type audit
```

Daily reports are also written to `reports/` during live operation. Audit output distinguishes:

- Paper strategy balances and equity.
- Actual Binance wallet, margin, and unrealized balances.
- External capital and unexplained differences.
- Unassigned fills, position mismatches, and other audit events.

An unexplained broker/local position mismatch or unresolved order blocks new entries instead of being hidden.

## Operational behavior

- Session: 13:00–21:00 UTC; `BIAS_L` ends at 16:00 UTC.
- Each strategy stops and flattens its five books at +$5 net daily PnL.
- Portfolio daily disaster stop: −10% from persisted session-start equity.
- Gross exposure cap: 3× fresh Binance margin equity.
- Closed-candle signals only; stale signals are not executed after reconnects.
- Client order IDs make submissions auditable and idempotent.
- Uncertain orders are reconciled before any resubmission.
- UTC rollover creates new deterministic assignments after positions are flat.

## Development

```bash
python -m pip install -e ".[dev]"
python -m unittest discover -s tests -v
# or: pytest
```

Important files:

```text
quant_config.json             Non-secret configuration
quant_trader/                 Research, execution, accounting, and CLI package
scripts/setup.ps1             Windows installer
scripts/setup.sh              macOS/Linux installer
tests/                        Offline unit and synthetic integration tests
```

## Known limitations

- Historical funding uses actual published rates with regular bar-open price as a mark-price approximation; live funding comes from Binance income records.
- Current exchange filters may be applied to historical simulations unless point-in-time rules are supplied.
- Testnet liquidity and fills can differ materially from production markets.
- Backtest results are research diagnostics, not deployment approval.

## Disclaimer

For research and Testnet use only. Futures trading involves substantial risk. No performance representation in this repository is a guarantee of future results.
