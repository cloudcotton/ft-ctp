"""K线合成与EMA计算.

- 纯内存, 不落盘历史行情
- 根据 Tick 实时合成指定周期 K 线
- 处理交易时段边界时间映射（10:15→10:14 等）
- 迭代计算多周期 EMA
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable


# ---------------------------------------------------------------------------
# 交易时段边界时间映射
# 将各收盘/休市边界 Tick 时间归入前一根 K 线，避免跨 K 线归属问题
#
# 商品期货 (SHFE/DCE/CZCE/INE):
#   10:15 → 10:14  中途休市边界（商品特有，CFFEX/GFEX 无此休市）
#   11:30 → 11:29  午休边界
#   15:00 → 14:59  日盘收盘
#
# CFFEX 股指期货 (IF/IH/IC/IM):
#   11:30 → 11:29  午休边界
#   15:00 → 14:59  日盘收盘（无 10:15 休市，无夜盘）
#
# CFFEX 国债期货 (T/TF/TS/TL):
#   11:30 → 11:29  午休边界
#   15:15 → 15:14  国债收盘（比股指多15分钟）
#   （共用 _CFFEX_SESSION_REMAP；15:00 ticks 在上一根 K 线内正常处理）
#
# market_type 特定夜盘收盘映射（集合竞价统一为 20:55-21:00）:
#   0: 无夜盘（CFFEX全品种、GFEX全品种、纯农产品等）
#   1: 23:00 收盘 —— DCE全部夜盘品种、CZCE全部夜盘品种、
#                    SHFE非金属(螺纹钢/热卷/橡胶/沥青/燃料油/纸浆等)、
#                    INE(20号胶/低硫燃料油)
#   3: 01:00 收盘 —— SHFE有色金属(铜/铝/锌/铅/镍/锡/氧化铝/不锈钢)、INE国际铜
#   4: 02:30 收盘 —— SHFE贵金属(黄金/白银)、INE原油
# ---------------------------------------------------------------------------
_COMMODITY_SESSION_REMAP: dict[str, str] = {
    "10:15": "10:14",
    "11:30": "11:29",
    "15:00": "14:59",
}

_CFFEX_SESSION_REMAP: dict[str, str] = {
    "11:30": "11:29",
    "15:00": "14:59",   # 股指期货收盘
    "15:15": "15:14",   # 国债期货收盘
}

# market_type 特定的夜盘收盘边界（不存在 market_type=2）
_MARKET_TYPE_REMAP: dict[int, dict[str, str]] = {
    1: {"23:00": "22:59"},   # DCE + CZCE + SHFE非金属 + INE部分
    3: {"01:00": "00:59"},   # SHFE有色金属 + INE国际铜
    4: {"02:30": "02:29"},   # SHFE贵金属 + INE原油
}


def remap_tick_time(hhmm: str, market_type: int = 0, is_cffex: bool = False) -> str:
    """将边界时间映射到前一分钟，确保边界 Tick 归入正确的 K 线。

    CFFEX 股指期货无 10:15 休市，使用独立映射表。
    """
    remap = _CFFEX_SESSION_REMAP if is_cffex else _COMMODITY_SESSION_REMAP
    t = remap.get(hhmm, hhmm)
    # market_type 特定夜盘收盘边界（仅商品期货有夜盘）
    if not is_cffex and market_type in _MARKET_TYPE_REMAP:
        t = _MARKET_TYPE_REMAP[market_type].get(t, t)
    return t


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class KLine:
    """单根 K 线."""
    open: float
    high: float
    low: float
    close: float
    volume: int
    open_time: datetime
    close_time: datetime | None = None   # None 表示当前未完成 K 线
    is_finished: bool = False


@dataclass
class EmaState:
    """单个 EMA 状态."""
    period: int
    value: float = 0.0
    initialized: bool = False

    def __post_init__(self) -> None:
        self._k = 2.0 / (self.period + 1)

    def update(self, price: float) -> float:
        """用新收盘价更新 EMA（严格基于已完成 K 线收盘价）."""
        if not self.initialized:
            self.value = price
            self.initialized = True
        else:
            self.value = price * self._k + self.value * (1.0 - self._k)
        return self.value


# ---------------------------------------------------------------------------
# K线管理器
# ---------------------------------------------------------------------------

class KLineManager:
    """单合约 K 线管理器.

    职责:
    - 接收 Tick 数据, 合成指定周期 K 线
    - 处理交易时段边界时间映射
    - 维护历史已完成 K 线列表（最多 MAX_HISTORY 根）
    - 迭代更新 EMA
    - K 线完成时触发回调
    """

    MAX_HISTORY = 120  # 最多保留已完成 K 线根数

    def __init__(
        self,
        instrument_id: str,
        period_minutes: int,
        ema_periods: list[int],
        market_type: int = 0,
        is_cffex: bool = False,
        on_bar_finished: Callable[["KLineManager"], None] | None = None,
    ) -> None:
        self.instrument_id = instrument_id
        self.period_minutes = period_minutes
        self.market_type = market_type
        self.is_cffex = is_cffex
        self.ema_states = {p: EmaState(p) for p in ema_periods}
        self._on_bar_finished = on_bar_finished

        # 历史已完成 K 线（index 0 = 最新完成）
        self._finished_bars: list[KLine] = []
        # 当前未完成 K 线
        self._current_bar: KLine | None = None
        # 上一个 Tick 的累积成交量（用于计算本 K 线内成交量）
        self._prev_volume: int = 0
        self._bar_start_minute: int = -1  # 当前 K 线所在的分钟桶编号

    # ---------- 对外接口 ----------

    def on_tick(self, last_price: float, volume: int, update_time: str, update_ms: int = 0) -> None:
        """处理一个 Tick."""
        try:
            hh, mm, ss = update_time.split(":")
            hhmm = f"{int(hh):02d}:{int(mm):02d}"
        except Exception:
            return

        # 交易时段边界时间映射（将边界 Tick 归入前一根 K 线）
        hhmm = remap_tick_time(hhmm, self.market_type, self.is_cffex)

        try:
            h, m = map(int, hhmm.split(":"))
        except Exception:
            return

        total_minutes = h * 60 + m
        bar_bucket = (total_minutes // self.period_minutes) * self.period_minutes

        if self._current_bar is None:
            # 新建第一根 K 线
            self._start_new_bar(bar_bucket, last_price, volume)
        elif bar_bucket != self._bar_start_minute:
            # 当前 K 线已结束，先收盘再新建
            self._close_bar(update_time)
            self._start_new_bar(bar_bucket, last_price, volume)
        else:
            # 更新当前 K 线
            bar = self._current_bar
            bar.high = max(bar.high, last_price)
            bar.low = min(bar.low, last_price)
            bar.close = last_price
            bar.volume += max(0, volume - self._prev_volume)

        self._prev_volume = volume

    def _start_new_bar(self, bar_bucket: int, price: float, volume: int) -> None:
        h, m = divmod(bar_bucket, 60)
        open_time = datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
        self._current_bar = KLine(
            open=price,
            high=price,
            low=price,
            close=price,
            volume=0,
            open_time=open_time,
        )
        self._bar_start_minute = bar_bucket
        self._prev_volume = volume

    def _close_bar(self, update_time: str) -> None:
        bar = self._current_bar
        if bar is None:
            return
        bar.is_finished = True
        bar.close_time = datetime.now()

        # 更新 EMA（严格基于已完成 K 线收盘价）
        for ema in self.ema_states.values():
            ema.update(bar.close)

        # 插入历史（最新的在前）
        self._finished_bars.insert(0, bar)
        if len(self._finished_bars) > self.MAX_HISTORY:
            self._finished_bars.pop()

        # 先置 None，再回调，使策略在 on_bar 中看到 current_bar = None
        self._current_bar = None

        if self._on_bar_finished:
            self._on_bar_finished(self)

    # ---------- 查询接口 ----------

    @property
    def current_bar(self) -> KLine | None:
        """当前未完成 K 线（K 线收盘回调期间为 None）."""
        return self._current_bar

    @property
    def last_bar(self) -> KLine | None:
        """最近一根已完成 K 线（prev[0]）."""
        return self._finished_bars[0] if self._finished_bars else None

    def get_finished_bar(self, index: int) -> KLine | None:
        """已完成 K 线，index=0 为最新."""
        if 0 <= index < len(self._finished_bars):
            return self._finished_bars[index]
        return None

    def get_ema(self, period: int) -> float | None:
        state = self.ema_states.get(period)
        return state.value if state and state.initialized else None

    def get_ema_values(self) -> dict[int, float]:
        return {p: s.value for p, s in self.ema_states.items() if s.initialized}

    @property
    def has_enough_data(self) -> bool:
        """所有 EMA 均已初始化."""
        return all(s.initialized for s in self.ema_states.values())

    def sorted_ema_values(self) -> list[float]:
        """返回从小到大排序的 EMA 值列表."""
        return sorted(v for v in self.get_ema_values().values())
