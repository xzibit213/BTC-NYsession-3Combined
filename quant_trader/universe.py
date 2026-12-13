"""Deterministic, auditable five-coin strategy assignments."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Sequence

from .config import STRATEGY_NAMES

SYMBOLS_PER_STRATEGY = 5


@dataclass(frozen=True, order=True)
class Assignment:
    session_date: str
    strategy: str
    symbols: tuple[str, ...]
    seed: int

    def canonical_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)

    @property
    def hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _shuffle(items: Sequence[str], seed: int, session_date: date) -> list[str]:
    """Fisher-Yates shuffle using SHA256(seed:date:counter), not global RNG."""
    result = list(items)
    entropy = hashlib.sha256(f"{seed}:{session_date.isoformat()}".encode()).digest()
    for counter, i in enumerate(range(len(result) - 1, 0, -1)):
        digest = hashlib.sha256(entropy + counter.to_bytes(4, "big")).digest()
        # Rejection sampling avoids modulo bias while remaining deterministic.
        limit = (1 << 64) - ((1 << 64) % (i + 1))
        offset, value = 0, limit
        while value >= limit:
            value = int.from_bytes(digest[offset:offset + 8], "big")
            if value < limit:
                break
            offset = (offset + 8) % 24
            if offset == 0:
                digest = hashlib.sha256(digest).digest()
        j = value % (i + 1)
        result[i], result[j] = result[j], result[i]
    return result


def assignments_for_session(symbols: Sequence[str], session_date: date, seed: int = 42,
                            strategies: Sequence[str] = STRATEGY_NAMES) -> dict[str, tuple[str, ...]]:
    if len(symbols) != 15 or len(set(symbols)) != 15:
        raise ValueError("Exactly 15 unique symbols are required")
    if len(strategies) != 3 or len(set(strategies)) != 3:
        raise ValueError("Exactly three unique strategies are required")
    shuffled = _shuffle(symbols, seed, session_date)
    answer = {
        strategy: tuple(shuffled[i * 5:(i + 1) * 5])
        for i, strategy in enumerate(strategies)
    }
    flattened = [s for group in answer.values() for s in group]
    if len(flattened) != 15 or len(set(flattened)) != 15:
        raise RuntimeError("Assignment overlap detected")
    return answer


def build_assignments(symbols: Sequence[str], session_date: date, seed: int = 42,
                      strategies: Sequence[str] = STRATEGY_NAMES) -> tuple[Assignment, ...]:
    mapping = assignments_for_session(symbols, session_date, seed, strategies)
    return tuple(Assignment(session_date.isoformat(), name, mapping[name], seed)
                 for name in strategies)


def canonical_session_json(symbols: Sequence[str], session_date: date, seed: int = 42,
                           strategies: Sequence[str] = STRATEGY_NAMES) -> str:
    mapping = assignments_for_session(symbols, session_date, seed, strategies)
    return json.dumps({
        "session_date": session_date.isoformat(), "seed": seed,
        "assignments": {k: list(v) for k, v in mapping.items()},
    }, separators=(",", ":"), sort_keys=True)


def session_hash(symbols: Sequence[str], session_date: date, seed: int = 42,
                 strategies: Sequence[str] = STRATEGY_NAMES) -> str:
    return hashlib.sha256(canonical_session_json(symbols, session_date, seed, strategies).encode()).hexdigest()


def assignment_rows(symbols: Sequence[str], session_date: date, seed: int = 42,
                    strategies: Sequence[str] = STRATEGY_NAMES) -> list[tuple[Any, ...]]:
    digest = session_hash(symbols, session_date, seed, strategies)
    return [
        (session_date.isoformat(), assignment.strategy, symbol, slot, seed, digest)
        for assignment in build_assignments(symbols, session_date, seed, strategies)
        for slot, symbol in enumerate(assignment.symbols)
    ]
