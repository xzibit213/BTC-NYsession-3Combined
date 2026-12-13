# Multi-Asset Quant Trader — Agent Guide

## Scope
Testnet-only research and execution for `BIAS_L`, `TP0.005`, and `GRID25_10` across 15 Binance USD-M perpetual contracts. Mainnet is disabled.

## Safe onboarding
1. Run `scripts/setup.ps1` on Windows or `scripts/setup.sh` on macOS/Linux.
2. Alternatively run `pip install -e .` and `quant-trader setup`.
3. Ask the user to edit `.env` themselves. Never display credentials.
4. Run `quant-trader check` for connectivity, One-Way Mode, and symbol rules.
5. Run `quant-trader dry-run` for `new_order_test` validation only.
6. Run offline tests after changes: `python -m unittest discover -s tests -v`.

## Research
- `quant-trader download --start 2023-01-01`
- `quant-trader backtest --start 2023-01-01`
- `quant-trader backtest --start 2023-01-01 --stress`
- `quant-trader research --start 2023-01-01`

Baseline logic is frozen unless explicitly changed by the user. Research variants are diagnostic only and must not be promoted automatically. Report costs, drawdowns, holdout results, data limitations, and multiple-testing diagnostics.

## Live operation
Signal-only:
`quant-trader live --confirm-testnet`

Order-enabled Testnet (requires fresh explicit confirmation):
`quant-trader live --confirm-testnet --enable-orders`

Do not start order-enabled execution merely because the user asked for analysis, installation, documentation, or deployment to GitHub.

## Accounting invariants
- Three paper ledgers begin at $1,000 each and persist across restarts.
- Binance is authoritative for actual balances, positions, fills, commissions, and funding.
- Every agent fill maps to a persisted client order ID, strategy, symbol, and session.
- Unknown positions or unassigned fills block new entries.
- No resubmission while an order outcome is uncertain.
- Daily PnL uses change in mark-to-market equity, including fees and funding.
- Each strategy flattens at +$5 net daily PnL; no shadow simulation.
- No strategy loss stops. Portfolio disaster stop is 10%; gross cap is 3× fresh broker equity.

## Incident reporting
Immediately report rejected/uncertain orders, position mismatches, unassigned fills/funding, timestamp errors, Hedge Mode, websocket/data gaps, or unavailable symbols. Do not silently reset state, fabricate balances, or force reconciliation values to match.
