"""CTP 交易接口封装.

负责:
- 连接交易前置机
- 穿透式认证 (ReqAuthenticate)
- 用户登录
- 合约信息查询 (乘数、保证金、最小变动价位)
- 账户权益查询
- 持仓查询
- 委托报单 / 撤单
- 回调解析 -> 推送到事件队列
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Callable

from backend.ctp.constants import (
    CONTINGENT_IMMEDIATELY,
    DIRECTION_BUY,
    DIRECTION_SELL,
    FORCE_CLOSE_NOT,
    HEDGE_SPECULATION,
    OFFSET_CLOSE,
    OFFSET_CLOSE_TODAY,
    OFFSET_CLOSE_YESTERDAY,
    OFFSET_OPEN,
    ORDER_PRICE_ANY,
    ORDER_PRICE_LIMIT,
    ORDER_STATUS_ALL_TRADED,
    ORDER_STATUS_CANCELED,
    TIME_CONDITION_GFD,
    TIME_CONDITION_IOC,
    VOLUME_CONDITION_AV,
)
from backend.logger import logger

try:
    from openctp_ctp import tdapi as ctp
    CTP_AVAILABLE = True
except ImportError:
    CTP_AVAILABLE = False
    ctp = None  # type: ignore


# ---------- 数据结构 ----------

@dataclass
class InstrumentInfo:
    instrument_id: str
    exchange_id: str
    price_tick: float        # 最小变动价位
    volume_multiplier: int   # 合约乘数
    margin_rate_long: float  # 多头保证金率
    margin_rate_short: float # 空头保证金率


@dataclass
class AccountInfo:
    balance: float           # 动态权益
    pre_balance: float       # 上一交易日静态权益
    available: float         # 可用资金
    margin: float            # 占用保证金
    close_profit: float      # 平仓盈亏
    position_profit: float   # 持仓盈亏
    trading_day: str = ""


@dataclass
class PositionDetail:
    instrument_id: str
    direction: str           # '0'=多, '1'=空
    total_volume: int        # 总持仓手数
    today_volume: int        # 今仓手数
    yesterday_volume: int    # 昨仓手数
    avg_open_price: float    # 均价
    open_cost: float         # 开仓成本
    margin: float            # 占用保证金


@dataclass
class OrderData:
    order_ref: str
    instrument_id: str
    direction: str           # DIRECTION_*
    offset: str              # OFFSET_*
    price: float
    volume_total: int
    volume_traded: int
    status: str              # ORDER_STATUS_*
    front_id: int
    session_id: int
    order_sys_id: str = ""
    insert_time: str = ""
    status_msg: str = ""
    exchange_id: str = ""


@dataclass
class TradeData:
    instrument_id: str
    order_ref: str
    trade_id: str
    direction: str
    offset: str
    price: float
    volume: int
    trade_time: str
    exchange_id: str = ""


# 事件类型
class TdEvent:
    AUTHENTICATED = "authenticated"
    LOGGED_IN = "logged_in"
    ORDER_UPDATE = "order_update"
    TRADE = "trade"
    ACCOUNT_UPDATE = "account_update"
    POSITION_UPDATE = "position_update"
    INSTRUMENT_UPDATE = "instrument_update"
    ERROR = "error"
    DISCONNECTED = "disconnected"


@dataclass
class TdEventData:
    event_type: str
    data: object = None


class TdApi:
    """交易 API 封装."""

    def __init__(
        self,
        td_front: str,
        broker_id: str,
        user_id: str,
        password: str,
        app_id: str,
        auth_code: str,
        flow_path: str = "./flow/td/",
    ) -> None:
        self._td_front = td_front
        self._broker_id = broker_id
        self._user_id = user_id
        self._password = password
        self._app_id = app_id
        self._auth_code = auth_code
        self._flow_path = flow_path

        self._api: "ctp.CThostFtdcTraderApi | None" = None
        self._spi: "_TdSpi | None" = None

        self._authenticated = threading.Event()
        self._logged_in = threading.Event()
        self._req_id = 0
        self._order_ref = 0
        self._order_ref_lock = threading.Lock()

        # 登录信息 (撤单时需要)
        self._front_id = 0
        self._session_id = 0
        self._trading_day = ""

        # 事件队列 -> 异步事件循环消费
        self._event_queue: asyncio.Queue[TdEventData] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        # 本地订单缓存
        self._orders: dict[str, OrderData] = {}
        self._orders_lock = threading.Lock()

        # 合约信息缓存
        self._instruments: dict[str, InstrumentInfo] = {}

        # 账户信息
        self._account: AccountInfo | None = None
        # 持仓
        self._positions: dict[str, PositionDetail] = {}

    def set_loop(self, loop: asyncio.AbstractEventLoop, event_queue: asyncio.Queue[TdEventData]) -> None:
        self._loop = loop
        self._event_queue = event_queue

    def _next_req_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def next_order_ref(self) -> str:
        with self._order_ref_lock:
            self._order_ref += 1
            return str(self._order_ref)

    def _push_event(self, event: TdEventData) -> None:
        if self._loop and self._event_queue:
            self._loop.call_soon_threadsafe(self._event_queue.put_nowait, event)

    # ---------- 生命周期 ----------

    def connect(self) -> None:
        if not CTP_AVAILABLE:
            logger.error("openctp_ctp 未安装, 无法连接交易")
            return
        import os
        os.makedirs(self._flow_path, exist_ok=True)
        self._api = ctp.CThostFtdcTraderApi.CreateFtdcTraderApi(self._flow_path)
        self._spi = _TdSpi(self)
        self._api.RegisterSpi(self._spi)
        self._api.SubscribePrivateTopic(ctp.THOST_TERT_QUICK)
        self._api.SubscribePublicTopic(ctp.THOST_TERT_QUICK)
        self._api.RegisterFront(self._td_front)
        self._api.Init()
        logger.system(f"[TD] 正在连接交易前置: {self._td_front}")

    def disconnect(self) -> None:
        if self._api:
            self._api.Release()
            self._api = None
        self._authenticated.clear()
        self._logged_in.clear()
        logger.system("[TD] 交易连接已断开")

    # ---------- 查询接口 ----------

    def query_account(self) -> None:
        req = ctp.CThostFtdcQryTradingAccountField()
        req.BrokerID = self._broker_id
        req.InvestorID = self._user_id
        self._api.ReqQryTradingAccount(req, self._next_req_id())

    def query_position(self) -> None:
        req = ctp.CThostFtdcQryInvestorPositionField()
        req.BrokerID = self._broker_id
        req.InvestorID = self._user_id
        self._api.ReqQryInvestorPosition(req, self._next_req_id())

    def query_instrument(self, instrument_id: str) -> None:
        req = ctp.CThostFtdcQryInstrumentField()
        req.InstrumentID = instrument_id
        self._api.ReqQryInstrument(req, self._next_req_id())

    # ---------- 报单接口 ----------

    def send_order(
        self,
        instrument_id: str,
        exchange_id: str,
        direction: str,
        offset: str,
        price: float,
        volume: int,
        price_type: str = ORDER_PRICE_LIMIT,
    ) -> str:
        """发送委托, 返回本地 order_ref."""
        order_ref = self.next_order_ref()
        req = ctp.CThostFtdcInputOrderField()
        req.BrokerID = self._broker_id
        req.InvestorID = self._user_id
        req.InstrumentID = instrument_id
        req.ExchangeID = exchange_id
        req.OrderRef = order_ref
        req.Direction = direction
        req.CombOffsetFlag = offset
        req.CombHedgeFlag = HEDGE_SPECULATION
        req.LimitPrice = price
        req.VolumeTotalOriginal = volume
        req.OrderPriceType = price_type
        req.TimeCondition = TIME_CONDITION_IOC if price_type == ORDER_PRICE_ANY else TIME_CONDITION_GFD
        req.VolumeCondition = VOLUME_CONDITION_AV
        req.MinVolume = 1
        req.ContingentCondition = CONTINGENT_IMMEDIATELY
        req.StopPrice = 0
        req.ForceCloseReason = FORCE_CLOSE_NOT
        req.IsAutoSuspend = 0
        self._api.ReqOrderInsert(req, self._next_req_id())
        logger.trade(
            f"[TD] 报单: ref={order_ref} {instrument_id} "
            f"{'买' if direction == DIRECTION_BUY else '卖'} "
            f"{'开' if offset == OFFSET_OPEN else '平'} "
            f"价={price} 量={volume}"
        )
        return order_ref

    def cancel_order(self, order: OrderData) -> None:
        """撤销委托."""
        req = ctp.CThostFtdcInputOrderActionField()
        req.BrokerID = self._broker_id
        req.InvestorID = self._user_id
        req.InstrumentID = order.instrument_id
        req.ExchangeID = order.exchange_id
        req.OrderRef = order.order_ref
        req.FrontID = order.front_id
        req.SessionID = order.session_id
        req.ActionFlag = '0'  # 撤单
        self._api.ReqOrderAction(req, self._next_req_id())
        logger.trade(f"[TD] 撤单: ref={order.order_ref} {order.instrument_id}")

    # ---------- 属性 ----------

    @property
    def is_logged_in(self) -> bool:
        return self._logged_in.is_set()

    @property
    def trading_day(self) -> str:
        return self._trading_day

    @property
    def account(self) -> AccountInfo | None:
        return self._account

    def get_position(self, instrument_id: str, direction: str) -> PositionDetail | None:
        key = f"{instrument_id}_{direction}"
        return self._positions.get(key)

    def get_instrument(self, instrument_id: str) -> InstrumentInfo | None:
        return self._instruments.get(instrument_id)

    def get_order(self, order_ref: str) -> OrderData | None:
        with self._orders_lock:
            return self._orders.get(order_ref)

    # ---------- 内部回调处理 (由 _TdSpi 调用) ----------

    def _on_front_connected(self) -> None:
        logger.system("[TD] 交易前置已连接, 发起穿透式认证")
        req = ctp.CThostFtdcReqAuthenticateField()
        req.BrokerID = self._broker_id
        req.UserID = self._user_id
        req.AppID = self._app_id
        req.AuthCode = self._auth_code
        self._api.ReqAuthenticate(req, self._next_req_id())

    def _on_front_disconnected(self, reason: int) -> None:
        self._authenticated.clear()
        self._logged_in.clear()
        logger.monitor(f"[TD] 交易前置断线, 原因={reason}, 等待重连...", "warning")
        self._push_event(TdEventData(TdEvent.DISCONNECTED, reason))

    def _on_rsp_authenticate(self, p, p_info, req_id: int, is_last: bool) -> None:
        if p_info and p_info.ErrorID != 0:
            logger.error(f"[TD] 穿透式认证失败: {p_info.ErrorMsg}")
            return
        self._authenticated.set()
        logger.system("[TD] 穿透式认证成功, 发起登录")
        req = ctp.CThostFtdcReqUserLoginField()
        req.BrokerID = self._broker_id
        req.UserID = self._user_id
        req.Password = self._password
        self._api.ReqUserLogin(req, self._next_req_id())

    def _on_rsp_user_login(self, p, p_info, req_id: int, is_last: bool) -> None:
        if p_info and p_info.ErrorID != 0:
            logger.error(f"[TD] 登录失败: {p_info.ErrorMsg}")
            return
        self._front_id = p.FrontID
        self._session_id = p.SessionID
        self._order_ref = int(p.MaxOrderRef) if p.MaxOrderRef else 0
        self._trading_day = p.TradingDay
        self._logged_in.set()
        logger.system(f"[TD] 交易登录成功, 交易日={p.TradingDay}, FrontID={p.FrontID}")
        self._push_event(TdEventData(TdEvent.LOGGED_IN, p.TradingDay))

    def _on_rsp_user_logout(self, p, p_info, req_id: int, is_last: bool) -> None:
        self._logged_in.clear()
        logger.system("[TD] 已登出")

    def _on_rtn_order(self, p) -> None:
        order = OrderData(
            order_ref=p.OrderRef,
            instrument_id=p.InstrumentID,
            exchange_id=p.ExchangeID,
            direction=p.Direction,
            offset=p.CombOffsetFlag[0],
            price=p.LimitPrice,
            volume_total=p.VolumeTotalOriginal,
            volume_traded=p.VolumeTraded,
            status=p.OrderStatus,
            front_id=p.FrontID,
            session_id=p.SessionID,
            order_sys_id=p.OrderSysID,
            insert_time=p.InsertTime,
            status_msg=p.StatusMsg,
        )
        with self._orders_lock:
            self._orders[p.OrderRef] = order
        self._push_event(TdEventData(TdEvent.ORDER_UPDATE, order))

        if order.status == ORDER_STATUS_ALL_TRADED:
            logger.trade(
                f"[TD] 全部成交: ref={order.order_ref} {order.instrument_id} "
                f"成交{order.volume_traded}手"
            )
        elif order.status == ORDER_STATUS_CANCELED:
            logger.trade(f"[TD] 已撤单: ref={order.order_ref} {order.instrument_id}")

    def _on_rtn_trade(self, p) -> None:
        trade = TradeData(
            instrument_id=p.InstrumentID,
            exchange_id=p.ExchangeID,
            order_ref=p.OrderRef,
            trade_id=p.TradeID,
            direction=p.Direction,
            offset=p.OffsetFlag,
            price=p.Price,
            volume=p.Volume,
            trade_time=p.TradeTime,
        )
        logger.trade(
            f"[TD] 成交回报: {p.InstrumentID} "
            f"{'买' if p.Direction == DIRECTION_BUY else '卖'} "
            f"价={p.Price} 量={p.Volume}"
        )
        self._push_event(TdEventData(TdEvent.TRADE, trade))

    def _on_rsp_qry_trading_account(self, p, p_info, req_id: int, is_last: bool) -> None:
        if p_info and p_info.ErrorID != 0:
            logger.error(f"[TD] 查询账户失败: {p_info.ErrorMsg}")
            return
        if p:
            self._account = AccountInfo(
                balance=p.Balance,
                pre_balance=p.PreBalance,
                available=p.Available,
                margin=p.CurrMargin,
                close_profit=p.CloseProfit,
                position_profit=p.PositionProfit,
                trading_day=p.TradingDay,
            )
            self._push_event(TdEventData(TdEvent.ACCOUNT_UPDATE, self._account))

    def _on_rsp_qry_investor_position(self, p, p_info, req_id: int, is_last: bool) -> None:
        if p_info and p_info.ErrorID != 0:
            logger.error(f"[TD] 查询持仓失败: {p_info.ErrorMsg}")
            return
        if p:
            pos = PositionDetail(
                instrument_id=p.InstrumentID,
                direction=p.PosiDirection,
                total_volume=p.Position,
                today_volume=p.TodayPosition,
                yesterday_volume=p.YdPosition,
                avg_open_price=p.OpenCost / p.Position if p.Position else 0,
                open_cost=p.OpenCost,
                margin=p.UseMargin,
            )
            key = f"{p.InstrumentID}_{p.PosiDirection}"
            self._positions[key] = pos
            self._push_event(TdEventData(TdEvent.POSITION_UPDATE, pos))

    def _on_rsp_qry_instrument(self, p, p_info, req_id: int, is_last: bool) -> None:
        if p:
            info = InstrumentInfo(
                instrument_id=p.InstrumentID,
                exchange_id=p.ExchangeID,
                price_tick=p.PriceTick,
                volume_multiplier=p.VolumeMultiple,
                margin_rate_long=0.0,
                margin_rate_short=0.0,
            )
            self._instruments[p.InstrumentID] = info
            self._push_event(TdEventData(TdEvent.INSTRUMENT_UPDATE, info))

    def _on_err_rtn_order_insert(self, p, p_info) -> None:
        msg = p_info.ErrorMsg if p_info else "未知错误"
        logger.monitor(f"[TD] 报单错误: {msg} (合约={p.InstrumentID if p else '?'})", "error")
        self._push_event(TdEventData(TdEvent.ERROR, {"type": "order_insert", "msg": msg}))

    def _on_err_rtn_order_action(self, p, p_info) -> None:
        msg = p_info.ErrorMsg if p_info else "未知错误"
        logger.monitor(f"[TD] 撤单错误: {msg}", "error")
        self._push_event(TdEventData(TdEvent.ERROR, {"type": "order_action", "msg": msg}))


class _TdSpi(ctp.CThostFtdcTraderSpi if CTP_AVAILABLE else object):  # type: ignore
    """CTP 交易回调实现."""

    def __init__(self, owner: TdApi) -> None:
        if CTP_AVAILABLE:
            super().__init__()
        self._owner = owner

    def OnFrontConnected(self) -> None:
        self._owner._on_front_connected()

    def OnFrontDisconnected(self, nReason: int) -> None:
        self._owner._on_front_disconnected(nReason)

    def OnRspAuthenticate(self, pRspAuthenticateField, pRspInfo, nRequestID, bIsLast) -> None:
        self._owner._on_rsp_authenticate(pRspAuthenticateField, pRspInfo, nRequestID, bIsLast)

    def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast) -> None:
        self._owner._on_rsp_user_login(pRspUserLogin, pRspInfo, nRequestID, bIsLast)

    def OnRspUserLogout(self, pUserLogout, pRspInfo, nRequestID, bIsLast) -> None:
        self._owner._on_rsp_user_logout(pUserLogout, pRspInfo, nRequestID, bIsLast)

    def OnRtnOrder(self, pOrder) -> None:
        self._owner._on_rtn_order(pOrder)

    def OnRtnTrade(self, pTrade) -> None:
        self._owner._on_rtn_trade(pTrade)

    def OnRspQryTradingAccount(self, pTradingAccount, pRspInfo, nRequestID, bIsLast) -> None:
        self._owner._on_rsp_qry_trading_account(pTradingAccount, pRspInfo, nRequestID, bIsLast)

    def OnRspQryInvestorPosition(self, pInvestorPosition, pRspInfo, nRequestID, bIsLast) -> None:
        self._owner._on_rsp_qry_investor_position(pInvestorPosition, pRspInfo, nRequestID, bIsLast)

    def OnRspQryInstrument(self, pInstrument, pRspInfo, nRequestID, bIsLast) -> None:
        self._owner._on_rsp_qry_instrument(pInstrument, pRspInfo, nRequestID, bIsLast)

    def OnErrRtnOrderInsert(self, pInputOrder, pRspInfo) -> None:
        self._owner._on_err_rtn_order_insert(pInputOrder, pRspInfo)

    def OnErrRtnOrderAction(self, pOrderAction, pRspInfo) -> None:
        self._owner._on_err_rtn_order_action(pOrderAction, pRspInfo)

    def OnRspError(self, pRspInfo, nRequestID, bIsLast) -> None:
        if pRspInfo:
            logger.error(f"[TD] 全局错误: {pRspInfo.ErrorMsg}")
