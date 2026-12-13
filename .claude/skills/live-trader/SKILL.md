---
name: live-trader
description: Safe setup, research, reporting, and explicitly confirmed Testnet execution for the multi-asset quant trader.
---

# Multi-Asset Quant Trader

1. Install with `pip install -e .` and run `quant-trader setup`.
2. Never display or commit secrets. Keep `BINANCE_TESTNET=true`; Mainnet is disabled.
3. Validate using `quant-trader check` and `quant-trader dry-run`.
4. Research with `download`, `backtest`, and `research` commands. Never auto-promote research variants.
5. Use `report --type daily|cumulative|audit` for broker-audited results.
6. Signal-only live mode: `quant-trader live --confirm-testnet`.
7. Order-enabled Testnet mode requires fresh explicit confirmation: `quant-trader live --confirm-testnet --enable-orders`.
8. Immediately report order, connection, data-gap, or reconciliation incidents. Do not hide them or alter state to make an audit pass.
