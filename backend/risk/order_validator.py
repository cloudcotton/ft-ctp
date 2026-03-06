"""事前风控: 指令规则校验.

报单发出前强制核验:
- 合约代码有效性
- 委托价格符合最小变动价位
- 委托数量符合单笔最大手数限制
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.logger import logger

if TYPE_CHECKING:
    from backend.ctp.td_api import InstrumentInfo


def align_price(price: float, price_tick: float) -> float:
    """将价格对齐到最近的合法报价（向下取整到 price_tick 的整数倍）.

    避免浮点二进制精度问题，使用 round(price/price_tick) 的整除方式。
    """
    if price_tick <= 0:
        return price
    n = round(price / price_tick)
    return round(n * price_tick, 10)


def _is_price_aligned(price: float, price_tick: float) -> bool:
    """检查价格是否为 price_tick 的整数倍（浮点安全版）.

    不使用 price % price_tick（存在精度陷阱），改为比较对齐后的差值。
    """
    aligned = align_price(price, price_tick)
    return abs(aligned - price) < price_tick * 1e-6


@dataclass
class ValidationResult:
    passed: bool
    reason: str = ""


class OrderValidator:
    """报单合规校验."""

    def __init__(self, max_volume_per_order: int = 20) -> None:
        self.max_volume_per_order = max_volume_per_order

    def validate(
        self,
        instrument_id: str,
        price: float,
        volume: int,
        instrument_info: "InstrumentInfo | None",
        is_open: bool = True,
    ) -> ValidationResult:
        # 合约有效性
        if instrument_info is None:
            msg = f"合约 {instrument_id} 信息未缓存, 拒绝报单"
            logger.monitor(msg, "warning")
            return ValidationResult(False, msg)

        # 最小变动价位检查 (允许市价=0)
        price_tick = instrument_info.price_tick
        if price > 0 and price_tick > 0:
            if not _is_price_aligned(price, price_tick):
                aligned = align_price(price, price_tick)
                msg = (
                    f"报单价格 {price} 不符合最小变动价位 {price_tick} "
                    f"(最近合法价={aligned}), 合约={instrument_id}"
                )
                logger.monitor(msg, "warning")
                return ValidationResult(False, msg)

        # 手数校验
        if volume <= 0:
            msg = f"委托数量 {volume} 无效"
            logger.monitor(msg, "warning")
            return ValidationResult(False, msg)

        # 防乌龙指限制仅对开仓单生效；平仓单（止损/强平）必须无条件放行
        if is_open and volume > self.max_volume_per_order:
            msg = (
                f"单笔开仓量 {volume} 超过限制 {self.max_volume_per_order}, "
                f"合约={instrument_id}"
            )
            logger.monitor(msg, "warning")
            return ValidationResult(False, msg)

        return ValidationResult(True)
