"""全局权益止损止盈监控.

每日初获取上一交易日静态权益, 结合设定比率计算当日账户级的绝对止损/止盈阈值.
盘中实时计算动态权益, 一旦越界, 无条件触发全平信号.
"""
from __future__ import annotations

from backend.logger import logger


class EquityMonitor:
    """账户权益监控."""

    def __init__(self, sl_ratio: float = -0.05, tp_ratio: float = 0.10) -> None:
        self.sl_ratio = sl_ratio  # 负数, 如 -0.05 = 亏损5%触发
        self.tp_ratio = tp_ratio  # 正数, 如 0.10 = 盈利10%触发

        self._pre_balance: float = 0.0  # 前日静态权益
        self._sl_threshold: float = 0.0
        self._tp_threshold: float = 0.0
        self._triggered: bool = False

    def init_daily(self, pre_balance: float) -> None:
        """每日开盘初始化阈值."""
        self._pre_balance = pre_balance
        self._sl_threshold = pre_balance * (1 + self.sl_ratio)
        self._tp_threshold = pre_balance * (1 + self.tp_ratio)
        self._triggered = False
        logger.system(
            f"[Risk] 权益止损线={self._sl_threshold:.2f}, "
            f"止盈线={self._tp_threshold:.2f} (前日权益={pre_balance:.2f})"
        )

    def check(self, current_balance: float) -> bool:
        """检查当前权益是否触发全平.

        返回 True 表示需要全平所有头寸.
        """
        if self._triggered or self._pre_balance == 0:
            return self._triggered

        if current_balance <= self._sl_threshold:
            self._triggered = True
            logger.monitor(
                f"[Risk] 账户权益止损触发! 当前权益={current_balance:.2f} "
                f"<= 止损线={self._sl_threshold:.2f}, 执行全平",
                "error",
            )
            return True

        if current_balance >= self._tp_threshold:
            self._triggered = True
            logger.monitor(
                f"[Risk] 账户权益止盈触发! 当前权益={current_balance:.2f} "
                f">= 止盈线={self._tp_threshold:.2f}, 执行全平",
                "warning",
            )
            return True

        return False

    @property
    def is_triggered(self) -> bool:
        return self._triggered

    def reset_daily(self) -> None:
        self._triggered = False
        self._pre_balance = 0.0
