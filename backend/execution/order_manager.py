"""委托执行管理器.

职责:
- 封装报单/撤单流程
- 超时后自动撤单并追价重发
- 整合事前风控校验
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from backend.ctp.constants import (
    DIRECTION_BUY,
    DIRECTION_SELL,
    OFFSET_OPEN,
    ORDER_PRICE_ANY,
    ORDER_PRICE_LIMIT,
    ORDER_STATUS_ALL_TRADED,
    ORDER_STATUS_CANCELED,
)
from backend.logger import logger
from backend.risk.circuit_breaker import CircuitBreaker
from backend.risk.duplicate_filter import DuplicateOrderFilter
from backend.risk.order_validator import OrderValidator

if TYPE_CHECKING:
    from backend.ctp.td_api import TdApi, OrderData, InstrumentInfo
    from backend.market.tick_processor import TickProcessor


@dataclass
class PendingOrder:
    """跟踪中的委托."""
    order_ref: str
    instrument_id: str
    exchange_id: str
    direction: str
    offset: str
    volume: int
    price: float
    resend_timeout: float
    send_time: datetime = field(default_factory=datetime.now)
    is_done: bool = False


class OrderManager:
    """委托执行管理器."""

    def __init__(
        self,
        td_api: "TdApi",
        validator: OrderValidator,
        dup_filter: DuplicateOrderFilter,
        circuit_breaker: CircuitBreaker,
        tick_processor: "TickProcessor",
    ) -> None:
        self._td = td_api
        self._validator = validator
        self._dup_filter = dup_filter
        self._breaker = circuit_breaker
        self._tick_processor = tick_processor
        self._pending: dict[str, PendingOrder] = {}
        self._watchdog_task: asyncio.Task | None = None

    # ---------- 对外接口 ----------

    def send_order(
        self,
        instrument_id: str,
        exchange_id: str,
        direction: str,
        offset: str,
        price: float,
        volume: int,
        resend_timeout: float = 5.0,
    ) -> str | None:
        """发送委托, 返回 order_ref 或 None(被拒绝)."""
        # 0. price=0 表示追价单：买用涨停价，卖用跌停价（国内期货标准做法）
        if price == 0:
            if direction == DIRECTION_BUY:
                price = self._tick_processor.get_upper_limit_price(instrument_id)
            else:
                price = self._tick_processor.get_lower_limit_price(instrument_id)
            if price == 0:
                logger.monitor(
                    f"[Exec] 无涨跌停价数据，拒绝追价单: {instrument_id}", "error"
                )
                return None

        # 1. 熔断检查
        if not self._breaker.can_send_order(instrument_id):
            return None

        # 2. 合规校验
        info = self._td.get_instrument(instrument_id)
        result = self._validator.validate(
            instrument_id, price, volume, info, is_open=(offset == OFFSET_OPEN)
        )
        if not result.passed:
            return None

        # 3. 防重单
        if not self._dup_filter.check(instrument_id, direction, offset, volume, price):
            return None

        # 4. 发送
        order_ref = self._td.send_order(
            instrument_id, exchange_id, direction, offset, price, volume
        )
        self._breaker.on_order_sent(instrument_id)

        # 5. 追踪超时
        pending = PendingOrder(
            order_ref=order_ref,
            instrument_id=instrument_id,
            exchange_id=exchange_id,
            direction=direction,
            offset=offset,
            volume=volume,
            price=price,
            resend_timeout=resend_timeout,
        )
        self._pending[order_ref] = pending
        return order_ref

    def on_order_update(self, order: "OrderData") -> None:
        """处理订单状态更新."""
        pending = self._pending.get(order.order_ref)
        if pending is None:
            return
        if order.status == ORDER_STATUS_ALL_TRADED:
            pending.is_done = True
            self._pending.pop(order.order_ref, None)
        elif order.status == ORDER_STATUS_CANCELED:
            pending.is_done = True
            self._pending.pop(order.order_ref, None)
            # 撤单成功后追价重发 (市价)
            remaining = order.volume_total - order.volume_traded
            if remaining > 0:
                logger.trade(
                    f"[Exec] 撤单后追价重发: {pending.instrument_id} "
                    f"剩余={remaining}手"
                )
                self.send_order(
                    instrument_id=pending.instrument_id,
                    exchange_id=pending.exchange_id,
                    direction=pending.direction,
                    offset=pending.offset,
                    price=0,
                    volume=remaining,
                    resend_timeout=pending.resend_timeout,
                )

    async def start_watchdog(self) -> None:
        """启动超时撤单 watchdog."""
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def stop_watchdog(self) -> None:
        if self._watchdog_task:
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            now = datetime.now()
            expired = [
                p for p in self._pending.values()
                if not p.is_done
                and (now - p.send_time).total_seconds() > p.resend_timeout
            ]
            for p in expired:
                order = self._td.get_order(p.order_ref)
                if order and order.status not in (ORDER_STATUS_ALL_TRADED, ORDER_STATUS_CANCELED):
                    logger.trade(
                        f"[Exec] 委托超时撤单: ref={p.order_ref} "
                        f"{p.instrument_id}"
                    )
                    self._td.cancel_order(order)
                    self._breaker.on_cancel_sent(p.instrument_id)

    def close_all_market(self, instrument_id: str, exchange_id: str) -> None:
        """强制市价全平指定合约.

        上期所/上期能源需区分平今/平昨；其余交易所统一使用 OFFSET_CLOSE。
        """
        from backend.ctp.constants import (
            DIRECTION_BUY, DIRECTION_SELL,
            resolve_close_offset,
        )

        for direction_char in ("2", "3"):  # PosiDirection: 2=多, 3=空
            pos = self._td.get_position(instrument_id, direction_char)
            if pos is None or pos.total_volume == 0:
                continue
            order_direction = DIRECTION_SELL if direction_char == "2" else DIRECTION_BUY
            if pos.yesterday_volume > 0:
                self.send_order(
                    instrument_id, exchange_id, order_direction,
                    resolve_close_offset(exchange_id, is_today=False),
                    0, pos.yesterday_volume,
                )
            if pos.today_volume > 0:
                self.send_order(
                    instrument_id, exchange_id, order_direction,
                    resolve_close_offset(exchange_id, is_today=True),
                    0, pos.today_volume,
                )
