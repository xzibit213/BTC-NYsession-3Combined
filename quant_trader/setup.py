"""Safe, non-interactive first-install setup. Never prints or requests secrets."""
from __future__ import annotations

import json
import shutil
import sys
from importlib import resources
from pathlib import Path

from dotenv import dotenv_values


def _copy_resource(name: str, destination: Path) -> bool:
    if destination.exists():
        print(f"Found existing {destination.name}; leaving it unchanged")
        return False
    text = resources.files("quant_trader").joinpath(name).read_text(encoding="utf-8")
    json.loads(text) if name.endswith(".json") else None
    destination.write_text(text, encoding="utf-8")
    print(f"Created {destination.name}")
    return True


def run_setup(with_testnet_check: bool = False) -> int:
    """Create local templates and validate safety; perform no network or order calls."""
    try:
        if sys.version_info < (3, 10):
            raise RuntimeError("Python 3.10 or newer is required")
        root = Path.cwd()
        _copy_resource("default_config.json", root / "quant_config.json")
        example = root / ".env.example"
        env = root / ".env"
        if not example.exists():
            _copy_resource("default.env.example", example)
        if not env.exists():
            shutil.copyfile(example, env)
            print("Created .env from the safe template")
        else:
            print("Found existing .env; leaving it unchanged")
        values = dotenv_values(env)
        if str(values.get("BINANCE_TESTNET", "true")).strip().lower() in ("0", "false", "no", "off"):
            raise RuntimeError("BINANCE_TESTNET=false is not supported. Set BINANCE_TESTNET=true")
        from .config import load_settings
        settings = load_settings(root / "quant_config.json")
        print(f"Configuration valid: {len(settings.symbols)} symbols, Testnet only")
        if with_testnet_check:
            print("Safety check passed: mainnet is disabled")
        print("\nNext steps:")
        print("  1. Edit .env and add Binance TESTNET API credentials (withdrawals disabled).")
        print("  2. Run: quant-trader check")
        print("  3. Run: quant-trader dry-run")
        print("  4. Run: quant-trader download --start 2023-01-01")
        print("  5. Run: quant-trader backtest --start 2023-01-01")
        print("\nNo orders were placed and no credentials were displayed.")
        return 0
    except Exception as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        return 1
