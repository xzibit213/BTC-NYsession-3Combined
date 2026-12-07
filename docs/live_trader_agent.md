# Live Trader Agent Specification
## Forward-Testing 3 Strategies on Binance Testnet (BTCUSDT 5m)

---

## 🎯 Mission
Run **live forward testing** of 3 quantitative strategies on Binance Futures Testnet (BTCUSDT 5m), 7 days/week, 13:00–21:00 UTC. Generate daily + cumulative performance reports. Execute real orders via Binance API. Log everything to SQLite + HTML/CSV reports.

---

## 📋 System Overview

| Component | Technology |
|-----------|------------|
| **Execution** | Binance Futures Testnet (WebSocket + REST) |
| **Data** | Live 5m klines via `kline` stream (`x=true` = closed) |
| **Strategies** | 3 parallel, independent paper balances |
| **Logging** | SQLite (`live_trades.db`) + CSV + HTML reports |
| **Schedule** | 13:00–21:00 UTC daily (incl. weekends) |
| **Reporting** | Daily at 21:05 UTC + cumulative on demand |

---

## ⚙️ Configuration (`.env`)

```bash
BINANCE_API_KEY=<your_testnet_key>
BINANCE_API_SECRET=<your_testnet_secret>
```

**Binance Testnet Setup:**
- https://testnet.binancefuture.com
- API Key: Futures Trading **ON**, Withdrawals **OFF**
- IP restriction: OFF or add your public IP

---

## 📊 Strategies (3 Parallel)

### Common Parameters
```python
SYMBOL = "BTCUSDT"
TIMEFRAME = "5m"
SESSION_START = 13   # 13:00 UTC
SESSION_END = 21     # 21:00 UTC
AM_END = 16          # BIAS_L session end
MIN_NOTIONAL_USD = 100.0   # $100/unit (covers 0.001 BTC min step)
MAX_UNITS = 10
STARTING_BALANCE = 1000.0  # paper tracking per strategy
```

### 1. BIAS_L (AM Only, 13:00–16:00 UTC)
```python
{
    "session": "am",
    "first_hour_bias": True,    # +1 long unit in first hour (13:00–14:00)
    "reduce_pct": 0.5,          # cut position 50% on color change
    "flip_confirm": 1,          # flip after 1 same-color bar
    "tp_bps": None,
    "sl_bps": None,
    "grid_step_bps": None,
    "max_grid": 0
}
```
**Logic**: First-hour long bias → on opposite color reduce 50% → on 2nd same-color bar flip direction.

### 2. TP0.005 (Full Session 13:00–21:00)
```python
{
    "session": "full",
    "first_hour_bias": False,
    "reduce_pct": 0.5,
    "flip_confirm": 1,
    "tp_bps": 50,      # 50 bps take profit
    "sl_bps": None,
    "grid_step_bps": None,
    "max_grid": 0
}
```
**Logic**: Enter on candle color → reduce 50% on color change → flip after 1 same-color → take profit at 50 bps.

### 3. GRID25_10 (Full Session 13:00–21:00)
```python
{
    "session": "full",
    "first_hour_bias": False,
    "reduce_pct": 0.5,
    "flip_confirm": 1,
    "tp_bps": None,
    "sl_bps": None,
    "grid_step_bps": 25,    # add 1 unit every 25 bps adverse
    "max_grid": 10          # max 10 grid levels
}
```
**Logic**: Same color logic + grid averaging down/up every 25 bps adverse move (max 10 levels).

---

## 🔧 Technical Implementation

### Indicators (Incremental, Updated Per Candle)
```python
EMA200: alpha = 2/(200+1), seeded with first 200 closes
ATR14:  alpha = 1/14, true range = max(H-L, |H-PC|, |L-PC|)
Donchian20: max(high[-20:]), min(low[-20:])
```
**Warmup**: Need 200 closed 5m candles before live signals.

### Position Sizing
- **Min notional**: $100/unit (covers Binance 0.001 BTC step ≈ $60)
- **Qty calc**: `qty = notional / price` → rounded to 0.001 BTC
- **Max exposure**: 10 units × $100 = $1,000 per strategy

### Signal Actions
| Action | Description |
|--------|-------------|
| `entry` | New position (1 unit) |
| `reduce` | Close `reduce_pct` (50%) of position |
| `flip` | Close all → open opposite (1 unit) |
| `tp` | Take profit at `tp_bps` |
| `sl` | Stop loss at `sl_bps` |
| `grid_add` | Add 1 unit at `grid_step_bps` adverse |
| `pyramid` | Add 1 unit on same-color continuation |
| `session_close` | Flatten at session end |

---

## 📁 Data Schema (`live_trades.db`)

### `trades`
```sql
id, strategy, timestamp, side, qty, price, notional,
order_id, signal_type, units_before, units_after, pnl, balance_after
```

### `equity`
```sql
id, strategy, timestamp, balance, unrealized_pnl, total_equity
```

### `candles`
```sql
id, timestamp, open, high, low, close, volume
```

---

## 📈 Reporting

### Daily (Auto at 21:05 UTC)
**Console + `reports/trades_YYYY-MM-DD.csv` + `reports/report_YYYY-MM-DD.html`**

```
============================================================
DAILY REPORT - 2026-12-07
============================================================

BIAS_L:
  Trades: 42 | Win%: 64.3% | PnL: $+23.45

TP0.005:
  Trades: 38 | Win%: 68.4% | PnL: $+18.90

GRID25_10:
  Trades: 51 | Win%: 72.5% | PnL: $+31.20

TOTAL PnL: $+73.55
============================================================
```

### Cumulative (On Demand)
```bash
python -c "from live_trader import generate_cumulative_report; print(generate_cumulative_report())"
```

---

## 🚀 Runtime Behavior

### Session Timeline (UTC)
| Time | Event |
|------|-------|
| 12:55 | You run `python live_trader.py` |
| 13:00 | Session start — warmup complete, live signals begin |
| 13:00–16:00 | BIAS_L active |
| 13:00–21:00 | TP0.005 + GRID25_10 active |
| 16:00 | BIAS_L flattens (session close) |
| 21:00 | TP0.005 + GRID25_10 flatten |
| 21:05 | Daily report generated + printed |

### WebSocket Flow
```
Binance kline stream (5m, x=true) 
  → on_kline() 
  → indicators.update() 
  → for each strategy: compute_signal() 
  → if signal: place_market_order() 
  → engine.apply_signal() 
  → log_trade() + log_equity() 
  → session_close check
```

### Error Handling
- WebSocket auto-reconnect via `UMFuturesWebsocketClient`
- Order failures logged, strategy continues
- Min qty enforcement (0.001 BTC)
- Ctrl+C → graceful stop, WebSocket close

---

## 📦 Deliverables (What You Hand to Claude Code)

### 1. `live_trader.py` — Complete Runnable Script
- All imports, classes, config, reporting
- Single file, ~500 lines
- Run: `python live_trader.py`

### 2. `.env` (You Create)
```bash
BINANCE_API_KEY=your_testnet_key
BINANCE_API_SECRET=your_testnet_secret
```

### 3. `requirements.txt`
```text
binance-connector
websocket-client
python-dotenv
pandas
numpy
```

---

## ✅ Acceptance Criteria (Claude Code Verifies)

1. **File exists**: `live_trader.py` + `.env` + `requirements.txt`
2. **Installs**: `pip install -r requirements.txt` succeeds
3. **Runs**: `python live_trader.py` starts without error
4. **Connects**: WebSocket connects to Binance Testnet
5. **Warmup**: Waits for 200 candles (or fetches history)
6. **Signals**: Logs "New 5m candle" + processes strategies
7. **Orders**: Places MARKET orders on Binance Testnet
8. **Logs**: Writes to `live_trades.db`
9. **Reports**: Generates daily report at 21:05 UTC
10. **Weekends**: Runs Sat/Sun without modification

---

## 🔑 Handoff Instructions for Claude Code

> **You are now the Live Trader Agent.**
>
> **Your job**: Execute the specification in `live_trader_agent.md` on the user's machine.
>
> **Steps**:
> 1. Verify `live_trader.py`, `.env`, `requirements.txt` exist
> 2. `pip install -r requirements.txt`
> 3. Confirm `.env` has valid Binance Testnet keys (Futures ON, Withdrawals OFF)
> 4. Run `python live_trader.py` daily at ~12:55 UTC
> 10. Monitor console for "New 5m candle" + order confirmations
> 11. At 21:05 UTC, verify daily report prints
> 12. Next day: repeat from step 4
>
> **Do not modify strategy logic** without explicit user approval.
> **Report issues** immediately (connection errors, order rejections, data gaps).
> **Daily report** = your primary output to the user.

---

## 📞 Support Commands (For User)

```bash
# View today's trades
sqlite3 live_trades.db "SELECT * FROM trades WHERE date(timestamp) = date('now');"

# View cumulative equity
sqlite3 live_trades.db "SELECT strategy, MAX(total_equity) FROM equity GROUP BY strategy;"

# Manual daily report
python -c "from live_trader import generate_daily_report; print(generate_daily_report()[0])"

# Cumulative report
python -c "from live_trader import generate_cumulative_report; print(generate_cumulative_report())"

# Stop gracefully
Ctrl+C  (in running terminal)
```

---

## ⚠️ Known Limitations (Do Not Fix Without Asking)

- No historical backfill on startup (indicators warm up live)
- No dynamic position sizing (fixed $100/unit)
- No risk limits / kill switches (demo account)
- Single symbol (BTCUSDT) only
- Testnet only — no live money
- No Telegram/Discord alerts (console only)

---

**End of Specification.**  
Hand this file to Claude Code with: *"Run the live trader per this spec."*