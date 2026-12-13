"""Public Binance USD-M data downloader with atomic, auditable caches."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import pandas as pd
import requests

log = logging.getLogger(__name__)
BASE_URL = "https://fapi.binance.com"
KLINE_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]
FUNDING_COLUMNS = ["timestamp", "funding_rate"]


def utc_ms(value: str | datetime) -> int:
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


class PublicDataClient:
    def __init__(self, timeout: int = 30, max_retries: int = 5):
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()

    def get(self, path: str, params: dict) -> list:
        for attempt in range(self.max_retries + 1):
            try:
                response = self.session.get(BASE_URL + path, params=params, timeout=self.timeout)
                if response.status_code in (418, 429):
                    retry = response.headers.get("Retry-After")
                    delay = float(retry) if retry else min(60.0, 2.0 ** attempt)
                    log.warning("Binance rate limit %s; sleeping %.1fs", response.status_code, delay)
                    time.sleep(delay)
                    continue
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, list):
                    raise RuntimeError(f"Unexpected Binance response: {payload}")
                return payload
            except (requests.RequestException, ValueError) as exc:
                if attempt >= self.max_retries:
                    raise RuntimeError(f"Public data request failed: {path} {params}") from exc
                time.sleep(min(30.0, 0.5 * 2 ** attempt))
        raise AssertionError("unreachable")

    def fetch_klines(self, symbol: str, start_ms: int, end_ms: int, interval: str = "5m") -> pd.DataFrame:
        rows: list[dict] = []
        cursor = start_ms
        while cursor < end_ms:
            payload = self.get("/fapi/v1/klines", {
                "symbol": symbol, "interval": interval, "startTime": cursor,
                "endTime": end_ms, "limit": 1500,
            })
            if not payload:
                break
            previous = cursor
            for item in payload:
                if int(item[6]) <= end_ms:
                    rows.append({
                        "timestamp": int(item[0]), "open": float(item[1]),
                        "high": float(item[2]), "low": float(item[3]),
                        "close": float(item[4]), "volume": float(item[5]),
                    })
            cursor = int(payload[-1][0]) + 1
            if cursor <= previous:
                raise RuntimeError("Kline pagination did not advance")
            if len(payload) < 1500:
                break
        return _clean(pd.DataFrame(rows, columns=KLINE_COLUMNS), KLINE_COLUMNS)

    def fetch_funding(self, symbol: str, start_ms: int, end_ms: int) -> pd.DataFrame:
        rows: list[dict] = []
        cursor = start_ms
        while cursor < end_ms:
            payload = self.get("/fapi/v1/fundingRate", {
                "symbol": symbol, "startTime": cursor, "endTime": end_ms, "limit": 1000,
            })
            if not payload:
                break
            previous = cursor
            rows.extend({"timestamp": int(x["fundingTime"]),
                         "funding_rate": float(x["fundingRate"])}
                        for x in payload if int(x["fundingTime"]) <= end_ms)
            cursor = int(payload[-1]["fundingTime"]) + 1
            if cursor <= previous:
                raise RuntimeError("Funding pagination did not advance")
            if len(payload) < 1000:
                break
        return _clean(pd.DataFrame(rows, columns=FUNDING_COLUMNS), FUNDING_COLUMNS)


def _clean(frame: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=columns)
    frame = frame[columns].copy()
    for column in columns:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    frame["timestamp"] = frame["timestamp"].astype("int64")
    return frame.drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)


def _read(path: Path, columns: list[str]) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=columns)
    # Corrupt caches must be repaired explicitly, never silently treated as empty.
    return _clean(pd.read_csv(path, compression="gzip"), columns)


def _atomic_merge(path: Path, frames: Iterable[pd.DataFrame], columns: list[str]) -> pd.DataFrame:
    frames = list(frames)
    nonempty = [frame for frame in frames if not frame.empty]
    merged = _clean(pd.concat(nonempty, ignore_index=True) if nonempty else pd.DataFrame(columns=columns), columns)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        merged.to_csv(temporary, index=False, compression="gzip")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return merged


def _download(symbol: str, start_ms: int, end_ms: int, kind: str, root: Path,
              client: PublicDataClient, interval: str = "5m") -> pd.DataFrame:
    if end_ms <= start_ms:
        raise ValueError("end_ms must be after start_ms")
    columns = KLINE_COLUMNS if kind == "klines" else FUNDING_COLUMNS
    path = root / kind / f"{symbol}.csv.gz"
    cached = _read(path, columns)
    requests_to_make: list[tuple[int, int]] = []
    if cached.empty:
        requests_to_make.append((start_ms, end_ms))
    else:
        first, last = int(cached.timestamp.iloc[0]), int(cached.timestamp.iloc[-1])
        step = 300000 if kind == "klines" else 1
        if start_ms < first:
            requests_to_make.append((start_ms, first - 1))
        if end_ms > last:
            requests_to_make.append((last + step, end_ms))
        # Existing internal holes remain visible in quality_report; no forward filling.
    fresh = []
    for left, right in requests_to_make:
        if left >= right:
            continue
        log.info("Downloading %s %s %s to %s", symbol, kind, left, right)
        fresh.append(client.fetch_klines(symbol, left, right, interval) if kind == "klines"
                     else client.fetch_funding(symbol, left, right))
    merged = _atomic_merge(path, [cached, *fresh], columns) if fresh else cached
    selected = merged[(merged.timestamp >= start_ms) & (merged.timestamp <= end_ms)].reset_index(drop=True)
    selected.attrs["cache_path"] = str(path)
    selected.attrs["coverage_complete"] = not selected.empty and int(selected.timestamp.iloc[-1]) >= end_ms - (300000 if kind == "klines" else 8 * 3600 * 1000)
    if not selected.attrs["coverage_complete"]:
        log.warning("%s %s cache does not cover the requested end; data may be pre-listing or unavailable", symbol, kind)
    return selected


def download_klines(symbol: str, start_ms: int, end_ms: int, interval: str = "5m",
                    client: PublicDataClient | None = None, root: str | Path = "data") -> pd.DataFrame:
    return _download(symbol, start_ms, end_ms, "klines", Path(root), client or PublicDataClient(), interval)


def download_funding(symbol: str, start_ms: int, end_ms: int,
                     client: PublicDataClient | None = None, root: str | Path = "data") -> pd.DataFrame:
    return _download(symbol, start_ms, end_ms, "funding", Path(root), client or PublicDataClient())


def load_cached(symbol: str, kind: str = "klines", root: str | Path = "data") -> pd.DataFrame:
    columns = KLINE_COLUMNS if kind == "klines" else FUNDING_COLUMNS
    return _read(Path(root) / kind / f"{symbol}.csv.gz", columns)


def quality_report(frame: pd.DataFrame, interval_ms: int = 300000) -> dict:
    if frame.empty:
        return {"rows": 0, "duplicates": 0, "gaps": None, "coverage_complete": False}
    differences = frame.timestamp.diff()
    gaps = differences[differences > interval_ms]
    return {
        "rows": int(len(frame)), "duplicates": int(frame.timestamp.duplicated().sum()),
        "first": int(frame.timestamp.iloc[0]), "last": int(frame.timestamp.iloc[-1]),
        "gaps": int(len(gaps)), "missing_intervals": int((gaps / interval_ms - 1).sum()),
        "non_monotonic": bool((differences.dropna() <= 0).any()),
    }


def download_all(symbols: Iterable[str], start_ms: int, end_ms: int, root: str | Path = "data") -> pd.DataFrame:
    client = PublicDataClient()
    summaries = []
    for symbol in symbols:
        klines = download_klines(symbol, start_ms, end_ms, client=client, root=root)
        funding = download_funding(symbol, start_ms, end_ms, client=client, root=root)
        summaries.append({"symbol": symbol, "klines": len(klines), "funding": len(funding),
                          **{f"kline_{k}": v for k, v in quality_report(klines).items() if k in ("gaps", "missing_intervals")}})
        log.info("%s: %d klines, %d funding rows", symbol, len(klines), len(funding))
    return pd.DataFrame(summaries)
