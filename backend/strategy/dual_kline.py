"""策略四: 双 K 线极值追踪止损.

以"前两根已完成 K 线" + "当前未完成 K 线"三者的极值为防守线, 动态追踪.
跌破区间最小值平多, 突破区间最大值平空.
"""
from __future__ import annotations

from backend.strategy.base import BaseStrategy, Signal
from backend.market.kline import KLineManager
from backend.ctp.md_api import TickData


class DualKlineStrategy(BaseStrategy):
    """双 K 线极值追踪止损."""

    def __init__(self) -> None:
        super().__init__("DualKline")
        self._position_direction: str = ""

    def activate(self, direction: str) -> None:
        self._position_direction = direction

    def deactivate(self) -> None:
        self._position_direction = ""

    def on_bar(self, mgr: KLineManager) -> str:
        return Signal.NONE

    def on_tick(self, tick: TickData, mgr: KLineManager) -> str:
        if not self.enabled or not self._position_direction:
            return Signal.NONE

        bar0 = mgr.get_finished_bar(0)  # 最新完成
        bar1 = mgr.get_finished_bar(1)  # 前一根完成
        curr = mgr.current_bar

        if bar0 is None or bar1 is None:
            return Signal.NONE

        price = tick.last_price
        direction = self._position_direction

        lows = [bar0.low, bar1.low]
        highs = [bar0.high, bar1.high]
        if curr:
            lows.append(curr.low)
            highs.append(curr.high)

        if direction == "long":
            if price <= min(lows):
                self.deactivate()
                return Signal.CLOSE_LONG
        else:
            if price >= max(highs):
                self.deactivate()
                return Signal.CLOSE_SHORT

        return Signal.NONE

    def reset(self) -> None:
        self.deactivate()
