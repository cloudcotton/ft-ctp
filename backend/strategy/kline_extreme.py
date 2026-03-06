"""策略三: K 线极值止损.

VBA 原始逻辑 (AutoCloseRT1):
  - 止损价在开仓成交时初始化 (ctp_OnTrade):
      多头: kline_sl = min(上根K线低点, 当前K线低点)；若固定止损价更高则取固定止损
      空头: kline_sl = max(上根K线高点, 当前K线高点)；若固定止损价更低则取固定止损
  - 每 Tick 检查:
      多头: price < kline_sl → 平多
      空头: price > kline_sl → 平空
  - 触发后归零

  注: 与策略二(fixed)、策略四(dual_kline)互斥，由 stop_loss_mode 控制。
"""
from __future__ import annotations

from backend.strategy.base import BaseStrategy, Signal
from backend.market.kline import KLineManager
from backend.ctp.md_api import TickData


class KlineExtremeStrategy(BaseStrategy):
    """K 线极值止损."""

    def __init__(self) -> None:
        super().__init__("KlineExtreme")
        self._position_direction: str = ""  # 'long' | 'short' | ''
        # 止损价（由引擎在成交回调时设置）
        self._kline_sl_price: float = 0.0

    def activate(self, direction: str) -> None:
        """开仓成交后激活，止损价由引擎在成交回调中设置。"""
        self._position_direction = direction

    def deactivate(self) -> None:
        self._position_direction = ""
        self._kline_sl_price = 0.0

    def on_bar(self, mgr: KLineManager) -> str:
        return Signal.NONE

    def on_tick(self, tick: TickData, mgr: KLineManager) -> str:
        if not self.enabled or not self._position_direction or self._kline_sl_price == 0.0:
            return Signal.NONE

        price = tick.last_price

        if self._position_direction == "long":
            if price < self._kline_sl_price:
                self.deactivate()
                return Signal.CLOSE_LONG
        else:
            if price > self._kline_sl_price:
                self.deactivate()
                return Signal.CLOSE_SHORT

        return Signal.NONE

    def reset(self) -> None:
        self.deactivate()
