"""Incremental closed-candle indicators; no future data is used."""
from __future__ import annotations

from collections import deque
import numpy as np


class Indicators:
    def __init__(self, max_len: int = 300):
        self.closes = deque(maxlen=max_len)
        self.highs = deque(maxlen=max_len)
        self.lows = deque(maxlen=max_len)
        self.opens = deque(maxlen=max_len)
        self.volumes = deque(maxlen=max_len)
        self.timestamps = deque(maxlen=max_len)
        self.ema200: float | None = None
        self.ema200_alpha = 2 / 201
        self.atr14: float | None = None
        self.atr14_alpha = 1 / 14
        self.prev_close: float | None = None

    def update(self, candle) -> None:
        o, h, low, c, v = candle.o, candle.h, candle.l, candle.c, candle.v
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(low)
        self.closes.append(c)
        self.volumes.append(v)
        self.timestamps.append(candle.t)
        if self.ema200 is None:
            self.ema200 = float(np.mean(self.closes)) if len(self.closes) >= 200 else c
        else:
            self.ema200 = c * self.ema200_alpha + self.ema200 * (1 - self.ema200_alpha)
        if self.prev_close is not None:
            tr = max(h - low, abs(h - self.prev_close), abs(low - self.prev_close))
            if self.atr14 is None:
                if len(self.closes) >= 14:
                    trs = []
                    for i in range(-14, 0):
                        hi, lo = self.highs[i], self.lows[i]
                        pc = self.closes[i - 1] if i - 1 >= -len(self.closes) else self.closes[0]
                        trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)))
                    self.atr14 = float(np.mean(trs))
                else:
                    self.atr14 = tr
            else:
                self.atr14 = tr * self.atr14_alpha + self.atr14 * (1 - self.atr14_alpha)
        self.prev_close = c

    def get_donchian(self, n: int = 20, exclude_last: bool = False):
        size = len(self.highs) - int(exclude_last)
        if size < n:
            return None, None
        highs = list(self.highs)[:size] if exclude_last else list(self.highs)
        lows = list(self.lows)[:size] if exclude_last else list(self.lows)
        return max(highs[-n:]), min(lows[-n:])

    def ready(self) -> bool:
        return len(self.closes) >= 200 and self.atr14 is not None
