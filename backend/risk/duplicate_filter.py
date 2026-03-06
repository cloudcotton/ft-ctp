"""防重复报单过滤器.

内存中设立滑动时间窗口防重检测.
若在极短时间内产生买卖方向、数量、价格完全一致的开仓指令, 拦截后续指令.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Tuple

from backend.logger import logger


@dataclass(frozen=True)
class OrderKey:
    instrument_id: str
    direction: str
    offset: str
    volume: int
    price: float


class DuplicateOrderFilter:
    """滑动时间窗口防重单."""

    def __init__(self, window_seconds: float = 1.0) -> None:
        self.window_seconds = window_seconds
        # key -> 最近一次时间戳
        self._recent: dict[OrderKey, float] = {}
        # instrument_id -> 当日被拦截的重单笔数
        self._dup_counts: dict[str, int] = {}

    def check(
        self,
        instrument_id: str,
        direction: str,
        offset: str,
        volume: int,
        price: float,
    ) -> bool:
        """返回 True=允许通过, False=拦截(重单)."""
        key = OrderKey(instrument_id, direction, offset, volume, price)
        now = time.monotonic()

        if key in self._recent:
            elapsed = now - self._recent[key]
            if elapsed < self.window_seconds:
                self._dup_counts[instrument_id] = self._dup_counts.get(instrument_id, 0) + 1
                logger.monitor(
                    f"[Risk] 防重单拦截: {instrument_id} {direction} {offset} "
                    f"量={volume} 价={price}, 间隔={elapsed:.3f}s < {self.window_seconds}s "
                    f"(今日累计拦截={self._dup_counts[instrument_id]}次)",
                    "warning",
                )
                return False

        self._recent[key] = now
        return True

    def get_dup_count(self, instrument_id: str) -> int:
        """返回指定合约今日被拦截的重单笔数."""
        return self._dup_counts.get(instrument_id, 0)

    def reset_daily(self) -> None:
        self._recent.clear()
        self._dup_counts.clear()
