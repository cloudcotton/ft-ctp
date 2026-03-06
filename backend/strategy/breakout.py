"""策略五: 抄底摸顶 (价格突破) 策略.

VBA 原始逻辑 (AutoOpenMA 中的抄底摸顶部分):

  抄底 (BuyBot):
    - P5BuyBot > 0 (设置了抄底价)
    - 本 K 线期间低点曾跌破目标价 (MdLowestPrice1 < P5BuyBot)
    - K 线最终收盘高于目标价 (TPrice > P5BuyBot)
    - P3RT = "k"（策略三 K 线极值止损开启）
    → 开多

  摸顶 (SellTop):
    - P6SellTop > 0 (设置了摸顶价)
    - 本 K 线期间高点曾突破目标价 (MdHighestPrice1 > P6SellTop)
    - K 线最终收盘低于目标价 (TPrice < P6SellTop)
    - P3RT = "k"
    → 开空

  无论是否成功开仓，只要 K 线收盘越过设定价，目标参数即刻归零。
"""
from __future__ import annotations

from backend.strategy.base import BaseStrategy, Signal
from backend.market.kline import KLineManager


class BreakoutStrategy(BaseStrategy):
    """抄底摸顶策略."""

    def __init__(self) -> None:
        super().__init__("Breakout")
        self.buy_target: float = 0.0   # 抄底价 (P5BuyBot)，0=关闭
        self.sell_target: float = 0.0  # 摸顶价 (P6SellTop)，0=关闭
        # 策略三 (K 线极值) 必须开启才能触发本策略
        self._kline_extreme_enabled: bool = False

    def set_kline_extreme_state(self, enabled: bool) -> None:
        self._kline_extreme_enabled = enabled

    def on_bar(self, mgr: KLineManager) -> str:
        if not self.enabled:
            return Signal.NONE
        if not self._kline_extreme_enabled:
            return Signal.NONE

        bar = mgr.last_bar
        if bar is None:
            return Signal.NONE

        close = bar.close
        signal = Signal.NONE

        # 抄底: K线期间低点触及目标价以下，且收盘站回目标价上方
        if self.buy_target > 0:
            target = self.buy_target          # 先保存，归零后仍可用于日志
            touched = bar.low < target
            reclaimed = close > target
            # 无论是否触发，只要收盘越过目标价或K线曾触及即归零
            if reclaimed or touched:
                self.buy_target = 0.0
            if touched and reclaimed:
                signal = Signal.OPEN_LONG

        # 摸顶: K线期间高点触及目标价以上，且收盘跌回目标价下方
        if self.sell_target > 0 and signal == Signal.NONE:
            target = self.sell_target
            touched = bar.high > target
            reclaimed = close < target
            if reclaimed or touched:
                self.sell_target = 0.0
            if touched and reclaimed:
                signal = Signal.OPEN_SHORT

        return signal

    def reset(self) -> None:
        self.buy_target = 0.0
        self.sell_target = 0.0
