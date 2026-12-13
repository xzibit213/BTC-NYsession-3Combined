"""Broker-audited daily and cumulative reports; no assumed close-price fills."""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .config import STRATEGY_NAMES, Settings
from .ledger import Ledger
from .metrics import performance_summary


def _frame(ledger: Ledger, query: str, params: tuple = ()) -> pd.DataFrame:
    with ledger.connect() as conn:
        return pd.read_sql_query(query, conn, params=params)


def daily_report(ledger: Ledger, settings: Settings, session_date: str | None = None,
                 write_files: bool = True):
    day = session_date or datetime.now(timezone.utc).date().isoformat()
    fills = _frame(ledger, "SELECT * FROM fills WHERE session_date=? ORDER BY timestamp", (day,))
    equity = _frame(ledger, "SELECT * FROM equity WHERE substr(timestamp,1,10)=? ORDER BY timestamp,id", (day,))
    sessions = _frame(ledger, "SELECT * FROM sessions WHERE session_date=?", (day,))
    lines = [f"AUDITED DAILY REPORT - {day}", "=" * 72]
    summary = {"session_date": day, "strategies": {}, "broker_audit": ledger.audit_summary()}
    for strategy in STRATEGY_NAMES:
        session = sessions[sessions.strategy == strategy]
        strat_fills = fills[fills.strategy == strategy] if not fills.empty else fills
        strat_equity = equity[equity.strategy == strategy] if not equity.empty else equity
        start = float(session.iloc[0].start_equity) if not session.empty else settings.starting_balance_per_strategy
        if not strat_equity.empty:
            end = float(strat_equity.iloc[-1].total_equity)
        else:
            end = ledger.balances()[strategy]
        pnl = end - start
        fees = float(strat_fills.commission.sum()) if not strat_fills.empty else 0.0
        realized = float(strat_fills.realized_pnl.sum()) if not strat_fills.empty else 0.0
        status = str(session.iloc[0].status) if not session.empty else "NOT_STARTED"
        lines.extend([
            f"{strategy}: status={status} net_day_pnl=${pnl:+.4f}",
            f"  broker_realized=${realized:+.4f} commissions=${fees:.4f} orders_with_fills={len(strat_fills)}",
            f"  start_equity=${start:.4f} end_equity=${end:.4f}",
        ])
        summary["strategies"][strategy] = {
            "status": status, "net_day_pnl": pnl, "broker_realized_pnl": realized,
            "commissions": fees, "fills": int(len(strat_fills)),
            "start_equity": start, "end_equity": end,
        }
    text = "\n".join(lines)
    csv_path = html_path = None
    if write_files:
        directory = Path(settings.report_directory)
        directory.mkdir(parents=True, exist_ok=True)
        csv_path = directory / f"audited_fills_{day}.csv"
        html_path = directory / f"audited_report_{day}.html"
        fills.to_csv(csv_path, index=False)
        audit_html = html.escape(json.dumps(summary["broker_audit"], indent=2, default=str))
        html_path.write_text(
            f"<html><body><h1>Audited Daily Report - {html.escape(day)}</h1><pre>{html.escape(text)}</pre>"
            f"<h2>Broker reconciliation</h2><pre>{audit_html}</pre><h2>Broker fills</h2>"
            f"{fills.to_html(index=False)}</body></html>", encoding="utf-8")
        (directory / f"audited_summary_{day}.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return text, csv_path, html_path


def cumulative_report(ledger: Ledger) -> str:
    equity = _frame(ledger, "SELECT * FROM equity ORDER BY timestamp,id")
    lines = ["AUDITED CUMULATIVE REPORT", "=" * 72]
    for strategy in STRATEGY_NAMES:
        values = equity[equity.strategy == strategy]
        if values.empty:
            lines.append(f"{strategy}: no equity observations; balance=${ledger.balances()[strategy]:.4f}")
            continue
        series = pd.Series(values.total_equity.to_numpy(float), index=pd.to_datetime(values.timestamp, utc=True))
        metrics = performance_summary(series)
        lines.append(
            f"{strategy}: equity=${series.iloc[-1]:.4f} net_pnl={metrics['net_pnl']} "
            f"max_drawdown_pct={metrics['max_drawdown_pct']} sharpe={metrics['annualized_sharpe']}"
        )
    lines.append(json.dumps(ledger.audit_summary(), indent=2, default=str))
    return "\n".join(lines)


def audit_report(ledger: Ledger) -> str:
    events = _frame(ledger, "SELECT * FROM audit_events ORDER BY id DESC LIMIT 100")
    return json.dumps({"summary": ledger.audit_summary(), "recent_events": events.to_dict("records")},
                      indent=2, default=str)
