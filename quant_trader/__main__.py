"""Unified CLI: setup, validate, backtest, research, report, live (Testnet only)."""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from .config import load_settings
from .data import download_all, utc_ms
from .live import InstanceLock, MultiAssetLiveTrader
from .broker import BinanceBroker
from .ledger import Ledger
from .reports import daily_report, cumulative_report, audit_report
from .research import WalkForwardResearch, cost_stress
from .backtest import Backtester

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[logging.FileHandler("quant_trader.log"), logging.StreamHandler()],
)
log = logging.getLogger(__name__)


def setup_broker(settings, orders_enabled: bool = False) -> BinanceBroker:
    return BinanceBroker(testnet=settings.allow_mainnet is False,
                         allow_mainnet=settings.allow_mainnet,
                         orders_enabled=orders_enabled)


def cmd_setup(args) -> int:
    from .setup import run_setup
    return run_setup(with_testnet_check=args.with_testnet_check)


def _end_ms(value: str | None) -> int:
    return utc_ms(value) if value else int(datetime.now(timezone.utc).timestamp() * 1000)


def cmd_check(args) -> int:
    settings = load_settings()
    broker = setup_broker(settings)
    log.info("Validating Testnet connectivity and symbol rules...")
    try:
        broker.sync_time()
        broker.load_symbol_rules(settings.symbols)
        if broker.position_mode().get("dualSidePosition"):
            log.error("Account is in Hedge Mode. Switch to One-Way Mode.")
            return 1
        account = broker.account()
        log.info("Check OK | Testnet=%s | availableBalance=%s | OneWay=True",
                 settings.allow_mainnet is False, account.get("availableBalance"))
        return 0
    except Exception as exc:
        log.error("Check failed: %s", exc)
        return 1


def cmd_dry_run(args) -> int:
    settings = load_settings()
    broker = setup_broker(settings, orders_enabled=False)
    log.info("Running dry-run via new_order_test...")
    try:
        broker.sync_time()
        broker.load_symbol_rules(settings.symbols)
        for symbol in settings.symbols[:3]:
            mark = float(broker.client.mark_price(symbol=symbol)["markPrice"])
            min_notional = broker.min_notional(symbol)
            test_notional = max(1000.0, min_notional * 10.0)
            qty = broker.usd_to_qty(symbol, test_notional, mark)
            broker.test_order(symbol, "BUY", qty)
        log.info("Dry-run OK: test orders accepted by Binance")
        return 0
    except Exception as exc:
        log.error("Dry-run failed: %s", exc)
        return 1


def cmd_download(args) -> int:
    settings = load_settings()
    start = utc_ms(args.start)
    end = _end_ms(args.end)
    log.info("Downloading data for %d symbols from %s to %s",
             len(settings.symbols), args.start, datetime.fromtimestamp(end / 1000, tz=timezone.utc).date().isoformat())
    summary = download_all(settings.symbols, start, end, args.root)
    print(summary.to_string(index=False))
    return 0


def cmd_backtest(args) -> int:
    settings = load_settings()
    bars = {sym: load_bars(sym, args.root, utc_ms(args.start), _end_ms(args.end)) for sym in settings.symbols}
    funding = {sym: load_funding(sym, args.root, utc_ms(args.start), _end_ms(args.end)) for sym in settings.symbols}
    if args.stress:
        report = cost_stress(settings, bars, funding)
        print(json.dumps(report, indent=2, default=str))
        return 0
    result = Backtester(settings, bars, funding, cost_multiplier=args.cost_multiplier).run()
    result.save(args.output)
    print(json.dumps(result.summary(), indent=2, default=str))
    return 0


def cmd_research(args) -> int:
    settings = load_settings()
    bars = {sym: load_bars(sym, args.root, utc_ms(args.start), _end_ms(args.end)) for sym in settings.symbols}
    funding = {sym: load_funding(sym, args.root, utc_ms(args.start), _end_ms(args.end)) for sym in settings.symbols}
    researcher = WalkForwardResearch(settings, bars, funding,
                                     train_days=args.train, test_days=args.test, holdout_days=args.holdout)
    report = researcher.run(args.output)
    print("Holdout selection:", report["final_selected_pre_holdout"])
    for strat, metrics in report["untouched_holdout_metrics"].items():
        print(f"  {strat}: net_pnl={metrics.get('net_pnl'):.2f} sharpe={metrics.get('annualized_sharpe')} deflated={metrics.get('deflated_sharpe_ratio')}")
    return 0


def cmd_report(args) -> int:
    settings = load_settings()
    ledger = Ledger(settings.database_path, settings)
    if args.type == "daily":
        print(daily_report(ledger, settings, args.date)[0])
    elif args.type == "cumulative":
        print(cumulative_report(ledger))
    elif args.type == "audit":
        print(audit_report(ledger))
    return 0


def cmd_live(args) -> int:
    if not args.confirm_testnet:
        log.error("This runs on Testnet. Add --confirm-testnet to proceed.")
        return 1
    settings = load_settings()
    lock = InstanceLock()
    try:
        lock.acquire()
    except RuntimeError as exc:
        log.error(str(exc))
        return 1
    broker = setup_broker(settings, orders_enabled=args.enable_orders)
    ledger = Ledger(settings.database_path, settings)
    try:
        trader = MultiAssetLiveTrader(settings, broker, ledger, orders_enabled=args.enable_orders)
        trader.start()
        return 0
    finally:
        lock.release()


def load_bars(symbol: str, root: str, start: int, end: int):
    from .data import download_klines
    return download_klines(symbol, start, end, root=root)


def load_funding(symbol: str, root: str, start: int, end: int):
    from .data import FUNDING_COLUMNS, download_funding
    import pandas as pd
    try:
        return download_funding(symbol, start, end, root=root)
    except RuntimeError as exc:
        log.warning("Funding unavailable for %s; continuing with an explicit empty series: %s", symbol, exc)
        return pd.DataFrame(columns=FUNDING_COLUMNS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quant_trader", description="Multi-asset quantitative trader (Testnet)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Create safe local templates and show first-run steps")
    p_setup.add_argument("--with-testnet-check", action="store_true",
                         help="Also confirm that mainnet is disabled (no network call)")
    sub.add_parser("check", help="Validate API keys, position mode, and symbol availability")
    sub.add_parser("dry-run", help="Submit test orders via new_order_test (no real orders)")
    p_dl = sub.add_parser("download", help="Download/update public klines + funding caches")
    p_dl.add_argument("--start", default="2023-01-01")
    p_dl.add_argument("--end")
    p_dl.add_argument("--root", default="data")

    p_bt = sub.add_parser("backtest", help="Run event-driven multi-asset backtest")
    p_bt.add_argument("--start", default="2023-01-01")
    p_bt.add_argument("--end")
    p_bt.add_argument("--root", default="data")
    p_bt.add_argument("--output", default="backtest_results")
    p_bt.add_argument("--cost-multiplier", type=float, default=1.0)
    p_bt.add_argument("--stress", action="store_true")

    p_rs = sub.add_parser("research", help="Run anchored walk-forward research with holdout")
    p_rs.add_argument("--start", default="2023-01-01")
    p_rs.add_argument("--end")
    p_rs.add_argument("--root", default="data")
    p_rs.add_argument("--output", default="research_results")
    p_rs.add_argument("--train", type=int, default=180)
    p_rs.add_argument("--test", type=int, default=60)
    p_rs.add_argument("--holdout", type=int, default=90)

    p_rp = sub.add_parser("report", help="Generate audited daily/cumulative/audit report from ledger")
    p_rp.add_argument("--type", choices=["daily", "cumulative", "audit"], default="daily")
    p_rp.add_argument("--date", default=None)

    p_live = sub.add_parser("live", help="Run multi-asset live trader on Testnet")
    p_live.add_argument("--confirm-testnet", action="store_true", required=False,
                        help="Required confirmation flag")
    p_live.add_argument("--enable-orders", action="store_true", default=False,
                        help="Actually place market orders (otherwise signals only)")

    return parser


def main() -> int:
    parser = build_parser()
    if len(sys.argv) == 1:
        parser.print_help()
        return 0
    args = parser.parse_args()
    commands = {
        "setup": cmd_setup,
        "check": cmd_check,
        "dry-run": cmd_dry_run,
        "download": cmd_download,
        "backtest": cmd_backtest,
        "research": cmd_research,
        "report": cmd_report,
        "live": cmd_live,
    }
    return commands[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
