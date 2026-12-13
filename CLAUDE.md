# Multi-Asset Quant Trader Agent

- Testnet only; Mainnet is disabled. Never set `BINANCE_TESTNET=false`.
- Follow `docs/live_trader_agent.md` and use the `quant-trader` CLI.
- Setup and safe validation: `quant-trader setup`, `quant-trader check`, `quant-trader dry-run`.
- Never print or commit secrets, `.env`, tokens, databases, logs, downloaded data, or generated reports.
- Preserve `BIAS_L`, `TP0.005`, and `GRID25_10` baseline logic without explicit user approval. Research candidates never auto-promote.
- Order-enabled Testnet execution requires explicit user confirmation immediately before `quant-trader live --confirm-testnet --enable-orders`.
- Report connection failures, rejected/uncertain orders, Hedge Mode, data gaps, and broker/local reconciliation failures immediately.
- The three $1,000 balances are paper sub-ledgers; Binance is authoritative for actual account balances, fills, fees, and funding.
