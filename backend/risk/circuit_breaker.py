"""报撤单笔数监控与熔断机制.

- 实时累加当日报单/撤单笔数
- 达到阈值 * 预警比例时触发预警
- 达到或超过 100% 时启动熔断, 拒绝该合约新的下单请求
"""
from __future__ import annotations

from dataclasses import dataclass, field

from backend.logger import logger


@dataclass
class InstrumentBreaker:
    instrument_id: str
    max_orders: int
    max_cancels: int
    alert_ratio: float = 0.8

    order_count: int = 0
    cancel_count: int = 0
    order_breaker_on: bool = False
    cancel_breaker_on: bool = False

    def on_order(self) -> None:
        self.order_count += 1
        ratio = self.order_count / self.max_orders
        if ratio >= 1.0 and not self.order_breaker_on:
            self.order_breaker_on = True
            logger.monitor(
                f"[Risk] 熔断触发: {self.instrument_id} 报单达 {self.order_count}/{self.max_orders}",
                "error",
            )
        elif ratio >= self.alert_ratio:
            logger.monitor(
                f"[Risk] 报单预警: {self.instrument_id} {self.order_count}/{self.max_orders} "
                f"({ratio*100:.0f}%)",
                "warning",
            )

    def on_cancel(self) -> None:
        self.cancel_count += 1
        ratio = self.cancel_count / self.max_cancels
        if ratio >= 1.0 and not self.cancel_breaker_on:
            self.cancel_breaker_on = True
            logger.monitor(
                f"[Risk] 熔断触发: {self.instrument_id} 撤单达 {self.cancel_count}/{self.max_cancels}",
                "error",
            )
        elif ratio >= self.alert_ratio:
            logger.monitor(
                f"[Risk] 撤单预警: {self.instrument_id} {self.cancel_count}/{self.max_cancels} "
                f"({ratio*100:.0f}%)",
                "warning",
            )

    def can_send_order(self) -> bool:
        # 撤单达上限后继续下单会产生无法撤销的死单，同样禁止
        return not self.order_breaker_on and not self.cancel_breaker_on

    def reset_daily(self) -> None:
        self.order_count = 0
        self.cancel_count = 0
        self.order_breaker_on = False
        self.cancel_breaker_on = False


class CircuitBreaker:
    """所有合约的熔断器管理。"""

    def __init__(self) -> None:
        self._breakers: dict[str, InstrumentBreaker] = {}

    def register(
        self,
        instrument_id: str,
        max_orders: int,
        max_cancels: int,
        alert_ratio: float = 0.8,
    ) -> None:
        self._breakers[instrument_id] = InstrumentBreaker(
            instrument_id, max_orders, max_cancels, alert_ratio
        )

    def on_order_sent(self, instrument_id: str) -> None:
        b = self._breakers.get(instrument_id)
        if b:
            b.on_order()

    def on_cancel_sent(self, instrument_id: str) -> None:
        b = self._breakers.get(instrument_id)
        if b:
            b.on_cancel()

    def can_send_order(self, instrument_id: str) -> bool:
        b = self._breakers.get(instrument_id)
        if b is None:
            return True
        if not b.can_send_order():
            logger.monitor(
                f"[Risk] 熔断中, 拒绝 {instrument_id} 报单请求", "error"
            )
            return False
        return True

    def reset_daily(self) -> None:
        for b in self._breakers.values():
            b.reset_daily()

    def get_stats(self, instrument_id: str) -> dict:
        b = self._breakers.get(instrument_id)
        if b is None:
            return {}
        return {
            "order_count": b.order_count,
            "max_orders": b.max_orders,
            "cancel_count": b.cancel_count,
            "max_cancels": b.max_cancels,
            "order_breaker": b.order_breaker_on,
            "cancel_breaker": b.cancel_breaker_on,
        }
