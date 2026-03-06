"""CTP 行情接口封装.

负责:
- 连接行情前置机
- 穿透式认证登录
- 合约行情订阅
- Tick 数据回调 -> 推送到 tick_queue
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Callable

from backend.logger import logger

if TYPE_CHECKING:
    pass

try:
    from openctp_ctp import mdapi as ctp
    CTP_AVAILABLE = True
except ImportError:
    CTP_AVAILABLE = False
    ctp = None  # type: ignore


@dataclass
class TickData:
    """标准化 Tick 数据."""
    instrument_id: str
    exchange_id: str
    last_price: float
    pre_settlement_price: float
    open_price: float
    highest_price: float
    lowest_price: float
    volume: int
    open_interest: float
    bid_price1: float
    bid_volume1: int
    ask_price1: float
    ask_volume1: int
    update_time: str        # HH:MM:SS
    update_millisec: int
    trading_day: str
    upper_limit_price: float = 0.0   # 涨停价
    lower_limit_price: float = 0.0   # 跌停价
    # 是否为开盘集合竞价的第一个 Tick (脏数据)
    is_first_tick: bool = False
    timestamp: datetime = field(default_factory=datetime.now)


class MdApi:
    """行情 API 封装, 线程安全."""

    def __init__(
        self,
        md_front: str,
        broker_id: str,
        user_id: str,
        password: str,
        flow_path: str = "./flow/md/",
    ) -> None:
        self._md_front = md_front
        self._broker_id = broker_id
        self._user_id = user_id
        self._password = password
        self._flow_path = flow_path

        self._api: "ctp.CThostFtdcMdApi | None" = None
        self._spi: "_MdSpi | None" = None
        self._connected = threading.Event()
        self._logged_in = threading.Event()
        self._req_id = 0

        # Tick 数据的异步队列 (主事件循环消费)
        self._tick_queue: asyncio.Queue[TickData] | None = None
        # 外部回调 (可选)
        self._on_tick: Callable[[TickData], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        # 订阅的合约集合
        self._subscribed: set[str] = set()
        # 记录首 Tick 状态 (每个合约每日第一个 Tick 为脏数据)
        self._first_tick_seen: set[str] = set()

    def set_loop(self, loop: asyncio.AbstractEventLoop, tick_queue: asyncio.Queue[TickData]) -> None:
        self._loop = loop
        self._tick_queue = tick_queue

    def _next_req_id(self) -> int:
        self._req_id += 1
        return self._req_id

    # ---------- 生命周期 ----------

    def connect(self) -> None:
        """创建并启动行情 API (在后台线程运行)."""
        if not CTP_AVAILABLE:
            logger.error("openctp_ctp 未安装, 无法连接行情")
            return
        import os
        os.makedirs(self._flow_path, exist_ok=True)
        self._api = ctp.CThostFtdcMdApi.CreateFtdcMdApi(self._flow_path)
        self._spi = _MdSpi(self)
        self._api.RegisterSpi(self._spi)
        self._api.RegisterFront(self._md_front)
        self._api.Init()
        logger.system(f"[MD] 正在连接行情前置: {self._md_front}")

    def disconnect(self) -> None:
        if self._api:
            self._api.Release()
            self._api = None
        self._connected.clear()
        self._logged_in.clear()
        logger.system("[MD] 行情连接已断开")

    def subscribe(self, instrument_ids: list[str]) -> None:
        """订阅合约行情."""
        if not self._api or not self._logged_in.is_set():
            logger.error("[MD] 尚未登录, 无法订阅行情")
            return
        new_ids = [i for i in instrument_ids if i not in self._subscribed]
        if new_ids:
            self._api.SubscribeMarketData([i.encode() for i in new_ids], len(new_ids))
            self._subscribed.update(new_ids)
            logger.system(f"[MD] 订阅合约: {new_ids}")

    def reset_first_tick(self) -> None:
        """新交易日开盘前重置首 Tick 标记."""
        self._first_tick_seen.clear()

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    @property
    def is_logged_in(self) -> bool:
        return self._logged_in.is_set()

    # ---------- 内部回调处理 (由 _MdSpi 调用, 运行在 CTP 线程) ----------

    def _on_front_connected(self) -> None:
        self._connected.set()
        logger.system("[MD] 行情前置已连接, 发起登录")
        req = ctp.CThostFtdcReqUserLoginField()
        req.BrokerID = self._broker_id
        req.UserID = self._user_id
        req.Password = self._password
        self._api.ReqUserLogin(req, self._next_req_id())

    def _on_front_disconnected(self, reason: int) -> None:
        self._connected.clear()
        self._logged_in.clear()
        logger.monitor(f"[MD] 行情前置断线, 原因={reason}, 等待重连...", "warning")

    def _on_rsp_user_login(self, p_login, p_info, req_id: int, is_last: bool) -> None:
        if p_info and p_info.ErrorID != 0:
            logger.error(f"[MD] 登录失败: {p_info.ErrorMsg}")
            return
        self._logged_in.set()
        logger.system(f"[MD] 行情登录成功, 交易日={p_login.TradingDay}")
        # 重订阅之前的合约
        if self._subscribed:
            ids = list(self._subscribed)
            self._api.SubscribeMarketData([i.encode() for i in ids], len(ids))

    def _on_rtn_depth_market_data(self, p: "ctp.CThostFtdcDepthMarketDataField") -> None:
        instrument_id = p.InstrumentID
        # 脏数据过滤: 开盘前集合竞价首 Tick
        is_first = instrument_id not in self._first_tick_seen
        if is_first:
            self._first_tick_seen.add(instrument_id)

        tick = TickData(
            instrument_id=instrument_id,
            exchange_id=p.ExchangeID,
            last_price=p.LastPrice,
            pre_settlement_price=p.PreSettlementPrice,
            open_price=p.OpenPrice,
            highest_price=p.HighestPrice,
            lowest_price=p.LowestPrice,
            volume=p.Volume,
            open_interest=p.OpenInterest,
            bid_price1=p.BidPrice1,
            bid_volume1=p.BidVolume1,
            ask_price1=p.AskPrice1,
            ask_volume1=p.AskVolume1,
            update_time=p.UpdateTime,
            update_millisec=p.UpdateMillisec,
            trading_day=p.TradingDay,
            upper_limit_price=p.UpperLimitPrice,
            lower_limit_price=p.LowerLimitPrice,
            is_first_tick=is_first,
        )

        if self._loop and self._tick_queue:
            self._loop.call_soon_threadsafe(self._tick_queue.put_nowait, tick)


class _MdSpi(ctp.CThostFtdcMdSpi if CTP_AVAILABLE else object):  # type: ignore
    """CTP 行情回调实现."""

    def __init__(self, owner: MdApi) -> None:
        if CTP_AVAILABLE:
            super().__init__()
        self._owner = owner

    def OnFrontConnected(self) -> None:
        self._owner._on_front_connected()

    def OnFrontDisconnected(self, nReason: int) -> None:
        self._owner._on_front_disconnected(nReason)

    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID: int, bIsLast: bool) -> None:
        self._owner._on_rsp_user_login(pRspUserLogin, pRspInfo, nRequestID, bIsLast)

    def OnRtnDepthMarketData(self, pDepthMarketData) -> None:
        self._owner._on_rtn_depth_market_data(pDepthMarketData)

    def OnRspSubMarketData(self, pSpecificInstrument, pRspInfo, nRequestID: int, bIsLast: bool) -> None:
        if pRspInfo and pRspInfo.ErrorID != 0:
            logger.error(f"[MD] 订阅失败: {pRspInfo.ErrorMsg}")
        elif pSpecificInstrument:
            logger.system(f"[MD] 订阅成功: {pSpecificInstrument.InstrumentID}")

    def OnRspError(self, pRspInfo, nRequestID: int, bIsLast: bool) -> None:
        if pRspInfo:
            logger.error(f"[MD] 错误: {pRspInfo.ErrorMsg}")
