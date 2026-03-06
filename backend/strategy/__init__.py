from .base import BaseStrategy, Signal
from .ema_trend import EmaTrendStrategy
from .fixed_sl_tp import FixedSlTpStrategy
from .kline_extreme import KlineExtremeStrategy
from .dual_kline import DualKlineStrategy
from .breakout import BreakoutStrategy

__all__ = [
    "BaseStrategy", "Signal",
    "EmaTrendStrategy", "FixedSlTpStrategy",
    "KlineExtremeStrategy", "DualKlineStrategy", "BreakoutStrategy",
]
