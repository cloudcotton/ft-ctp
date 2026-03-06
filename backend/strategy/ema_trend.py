"""策略一: 三均线趋势策略.

开仓: 收盘价首次(或连续两次)站上 EMA20/40/60 之上时开多; 跌破三线时开空.
平仓: 收盘价跌破三线中最高的均线时平多; 突破三线中最低的均线时平空.
"""
from __future__ import annotations

from backend.strategy.base import BaseStrategy, Signal
from backend.market.kline import KLineManager


class EmaTrendStrategy(BaseStrategy):
    """三均线趋势策略."""

    def __init__(self, double_confirm: bool = False, auto_open: bool = True) -> None:
        super().__init__("EmaTrend")
        self.double_confirm = double_confirm  # True=双 K 线确认
        self.auto_open = auto_open

        # 双 K 线确认时, 记录上一根 K 线的位置状态
        self._prev_above: bool | None = None  # True=上穿, False=下穿
        self._prev_below: bool | None = None

    def on_bar(self, mgr: KLineManager) -> str:
        if not self.enabled or not mgr.has_enough_data:
            return Signal.NONE

        bar = mgr.last_bar
        if bar is None:
            return Signal.NONE

        close = bar.close
        ema_vals = mgr.sorted_ema_values()  # 从小到大
        if len(ema_vals) < 3:
            return Signal.NONE

        ema_min = ema_vals[0]
        ema_max = ema_vals[-1]

        above_all = close > ema_max   # 收盘价在三条均线之上
        below_all = close < ema_min   # 收盘价在三条均线之下

        signal = Signal.NONE

        if self.double_confirm:
            # 开多: 本 K 线和上一 K 线均在三线之上
            if self.auto_open and above_all and self._prev_above is True:
                signal = Signal.OPEN_LONG
            # 开空: 本 K 线和上一 K 线均在三线之下
            elif self.auto_open and below_all and self._prev_below is True:
                signal = Signal.OPEN_SHORT
            # 平多: 跌破最高均线
            elif close < ema_max:
                signal = Signal.CLOSE_LONG
            # 平空: 突破最低均线
            elif close > ema_min:
                signal = Signal.CLOSE_SHORT

            self._prev_above = above_all
            self._prev_below = below_all
        else:
            # 单 K 线确认
            if self.auto_open and above_all:
                signal = Signal.OPEN_LONG
            elif self.auto_open and below_all:
                signal = Signal.OPEN_SHORT
            elif close < ema_max:
                signal = Signal.CLOSE_LONG
            elif close > ema_min:
                signal = Signal.CLOSE_SHORT

        return signal

    def reset(self) -> None:
        self._prev_above = None
        self._prev_below = None
