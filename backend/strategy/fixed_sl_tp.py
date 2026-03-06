"""策略二: 固定点数止损止盈.

开仓后根据静态参数瞬间计算出绝对止损/止盈价.
触价即触发平仓, 触发后参数自动归零.
"""
from __future__ import annotations

from backend.strategy.base import BaseStrategy, Signal
from backend.market.kline import KLineManager
from backend.ctp.md_api import TickData


class FixedSlTpStrategy(BaseStrategy):
    """固定点数止损止盈."""

    def __init__(self, stop_loss_ticks: int = 0, take_profit_ticks: int = 0) -> None:
        super().__init__("FixedSlTp")
        self.stop_loss_ticks = stop_loss_ticks
        self.take_profit_ticks = take_profit_ticks

        # 当前持仓的止损/止盈价 (0=未设置)
        self._sl_price: float = 0.0
        self._tp_price: float = 0.0
        self._position_direction: str = ""  # 'long' | 'short' | ''

    def set_entry(self, entry_price: float, direction: str, price_tick: float) -> None:
        """开仓成交后设置止损止盈价."""
        self._position_direction = direction
        if direction == "long":
            self._sl_price = entry_price - self.stop_loss_ticks * price_tick if self.stop_loss_ticks else 0.0
            self._tp_price = entry_price + self.take_profit_ticks * price_tick if self.take_profit_ticks else 0.0
        else:
            self._sl_price = entry_price + self.stop_loss_ticks * price_tick if self.stop_loss_ticks else 0.0
            self._tp_price = entry_price - self.take_profit_ticks * price_tick if self.take_profit_ticks else 0.0

    def clear(self) -> None:
        """平仓后清除止损止盈状态."""
        self._sl_price = 0.0
        self._tp_price = 0.0
        self._position_direction = ""

    def on_bar(self, mgr: KLineManager) -> str:
        return Signal.NONE

    def on_tick(self, tick: TickData, mgr: KLineManager) -> str:
        if not self.enabled or not self._position_direction:
            return Signal.NONE

        price = tick.last_price
        direction = self._position_direction

        if direction == "long":
            if self._sl_price and price <= self._sl_price:
                self.clear()
                return Signal.CLOSE_LONG
            if self._tp_price and price >= self._tp_price:
                self.clear()
                return Signal.CLOSE_LONG
        else:
            if self._sl_price and price >= self._sl_price:
                self.clear()
                return Signal.CLOSE_SHORT
            if self._tp_price and price <= self._tp_price:
                self.clear()
                return Signal.CLOSE_SHORT

        return Signal.NONE

    def reset(self) -> None:
        self.clear()
