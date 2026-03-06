"""Tick 处理器.

- 接收原始 Tick
- ValidTick 时间过滤（按交易所类型区分）
  - 商品期货: 集合竞价 8:55 起，日盘至 15:00，夜盘 20:55 起（跨午夜）
  - CFFEX 股指: 集合竞价 9:25 起，日盘至 15:00，无夜盘
  - 每合约维护「已进入有效时段」标志，一旦 True 则该 session 内所有 Tick 均有效
- 集合竞价首 Tick 丢弃（is_first_tick）
  - 商品日盘: 8:55~8:59；商品夜盘: 20:55~20:59；CFFEX: 9:25~9:29
- 分发到各合约的 KLineManager
"""
from __future__ import annotations

from backend.ctp.md_api import TickData
from backend.logger import logger
from backend.market.kline import KLineManager


def _in_valid_session(update_time: str, is_cffex: bool, has_night: bool) -> bool:
    """判断 Tick 时间是否属于有效交易时段（用于 ValidTick 触发）。

    商品期货: 8:55(集合竞价) ~ 15:00 日盘，20:55 ~ 次日 03:00 夜盘
    CFFEX:   9:25(集合竞价) ~ 15:00，无夜盘
    """
    try:
        h, m, s = map(int, update_time.split(":"))
        total_min = h * 60 + m
        if is_cffex:
            # CFFEX: 集合竞价 9:25，股指至 14:59，国债至 15:15；无夜盘
            if 9 * 60 + 25 <= total_min < 15 * 60 + 16:
                return True
        else:
            # 商品期货: 集合竞价 8:55，日盘至 14:59
            if 8 * 60 + 55 <= total_min < 15 * 60:
                return True
            # 夜盘: 20:55（集合竞价）起，跨午夜至 03:00
            if has_night:
                if total_min >= 20 * 60 + 55:
                    return True
                if total_min < 3 * 60:
                    return True
    except Exception:
        pass
    return False


def _in_auction_period(update_time: str, is_cffex: bool, has_night: bool) -> bool:
    """判断 Tick 时间是否处于集合竞价阶段（首 Tick 应丢弃的时间窗口）。

    商品日盘集合竞价: 8:55~8:59
    商品夜盘集合竞价: 20:55~20:59
    CFFEX 集合竞价:   9:25~9:29

    盘中重连时收到的第一个 Tick 不在上述窗口内，不应丢弃。
    """
    try:
        h, m, s = map(int, update_time.split(":"))
        total_min = h * 60 + m
        if is_cffex:
            # CFFEX 集合竞价: 9:25~9:29
            if 9 * 60 + 25 <= total_min <= 9 * 60 + 29:
                return True
        else:
            # 商品日盘集合竞价: 8:55~8:59
            if 8 * 60 + 55 <= total_min <= 8 * 60 + 59:
                return True
            # 商品夜盘集合竞价: 20:55~20:59
            if has_night and 20 * 60 + 55 <= total_min <= 20 * 60 + 59:
                return True
    except Exception:
        pass
    return False


class TickProcessor:
    """Tick 处理分发中心."""

    def __init__(self) -> None:
        # instrument_id -> KLineManager
        self._managers: dict[str, KLineManager] = {}
        # instrument_id -> 是否已进入有效时段（ValidTick 标志）
        self._valid_session: dict[str, bool] = {}
        # instrument_id -> 是否已消耗首 Tick（FirstTick 标志）
        self._first_tick_consumed: dict[str, bool] = {}
        # instrument_id -> 是否为 CFFEX 股指期货
        self._is_cffex: dict[str, bool] = {}
        # instrument_id -> 是否有夜盘
        self._has_night: dict[str, bool] = {}
        # instrument_id -> 最新 Tick（用于获取涨跌停价）
        self._last_ticks: dict[str, TickData] = {}

    def register(self, manager: KLineManager, exchange_id: str = "", market_type: int = 0) -> None:
        iid = manager.instrument_id
        self._managers[iid] = manager
        self._valid_session[iid] = False
        self._first_tick_consumed[iid] = False
        self._is_cffex[iid] = (exchange_id.upper() == "CFFEX")
        self._has_night[iid] = (market_type != 0)
        logger.system(f"[Market] 注册合约 K 线管理器: {iid} {manager.period_minutes}min")

    def process(self, tick: TickData) -> None:
        """处理一个 Tick."""
        iid = tick.instrument_id
        mgr = self._managers.get(iid)
        if mgr is None:
            return

        is_cffex = self._is_cffex.get(iid, False)
        has_night = self._has_night.get(iid, False)

        # ---- ValidTick 过滤 ----
        if not self._valid_session.get(iid, False):
            if _in_valid_session(tick.update_time, is_cffex, has_night):
                self._valid_session[iid] = True
                logger.system(f"[Market] {iid} 进入有效时段: {tick.update_time}")
            else:
                return  # 未进入有效时段，丢弃

        # ---- 集合竞价首 Tick 丢弃 ----
        # 仅当首 Tick 处于集合竞价时段时才丢弃；盘中重连时的首 Tick 保留。
        if not self._first_tick_consumed.get(iid, False):
            self._first_tick_consumed[iid] = True
            if _in_auction_period(tick.update_time, is_cffex, has_night):
                logger.monitor(
                    f"[Market] 丢弃 {iid} 集合竞价首 Tick: "
                    f"price={tick.last_price} time={tick.update_time}"
                )
                return  # 集合竞价 Tick 不合成 K 线
            # 盘中重连：首 Tick 正常处理，不丢弃
            logger.system(
                f"[Market] {iid} 盘中首 Tick（非集合竞价）正常处理: "
                f"time={tick.update_time}"
            )

        # ---- 过滤无效价格 ----
        if tick.last_price <= 0:
            return

        self._last_ticks[iid] = tick
        mgr.on_tick(
            last_price=tick.last_price,
            volume=tick.volume,
            update_time=tick.update_time,
            update_ms=tick.update_millisec,
        )

    def get_manager(self, instrument_id: str) -> KLineManager | None:
        return self._managers.get(instrument_id)

    def get_upper_limit_price(self, instrument_id: str) -> float:
        tick = self._last_ticks.get(instrument_id)
        return tick.upper_limit_price if tick else 0.0

    def get_lower_limit_price(self, instrument_id: str) -> float:
        tick = self._last_ticks.get(instrument_id)
        return tick.lower_limit_price if tick else 0.0

    def get_last_price(self, instrument_id: str) -> float | None:
        """获取合约最新价（来自当前或最近完成的 K 线）."""
        mgr = self._managers.get(instrument_id)
        if mgr is None:
            return None
        if mgr.current_bar:
            return mgr.current_bar.close
        if mgr.last_bar:
            return mgr.last_bar.close
        return None

    def reset_daily(self) -> None:
        """新交易日重置（EMA 不重置，K 线历史清空）."""
        for iid, mgr in self._managers.items():
            mgr._finished_bars.clear()
            mgr._current_bar = None
            mgr._prev_volume = 0
            self._valid_session[iid] = False
            self._first_tick_consumed[iid] = False
        logger.system("[Market] 已重置日内 K 线状态")
