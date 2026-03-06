"""策略基类."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.market.kline import KLineManager
    from backend.ctp.md_api import TickData


class Signal:
    """策略信号."""
    NONE = "none"
    OPEN_LONG = "open_long"
    OPEN_SHORT = "open_short"
    CLOSE_LONG = "close_long"
    CLOSE_SHORT = "close_short"


class BaseStrategy(ABC):
    """所有策略的基类."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.enabled: bool = True

    @abstractmethod
    def on_bar(self, mgr: "KLineManager") -> str:
        """K 线完成时调用, 返回 Signal.*"""
        ...

    def on_tick(self, tick: "TickData", mgr: "KLineManager") -> str:
        """每 Tick 调用 (用于止损止盈等实时检查), 默认无操作."""
        return Signal.NONE

    def reset(self) -> None:
        """新交易日重置状态."""
