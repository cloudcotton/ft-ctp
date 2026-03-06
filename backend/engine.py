"""交易引擎: 所有组件的协调中枢.

职责:
- 初始化和持有所有子系统
- 消费 Tick 队列 -> 驱动行情处理 -> 驱动策略判断 -> 驱动风控 -> 驱动报单执行
- 消费交易事件队列 -> 更新持仓/账户状态
- 提供全局紧急控制 (Kill Switch)
- 暴露状态快照给 REST API
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.risk.order_validator import align_price

from backend.config import ConfigManager, ContractConfig
from backend.ctp.md_api import MdApi, TickData
from backend.ctp.td_api import (
    TdApi, TdEvent, TdEventData,
    AccountInfo, OrderData, TradeData,
)
from backend.ctp.constants import (
    DIRECTION_BUY, DIRECTION_SELL,
    OFFSET_OPEN,
    resolve_close_offset,
)
from backend.market.kline import KLineManager
from backend.market.tick_processor import TickProcessor
from backend.strategy.ema_trend import EmaTrendStrategy
from backend.strategy.fixed_sl_tp import FixedSlTpStrategy
from backend.strategy.kline_extreme import KlineExtremeStrategy
from backend.strategy.dual_kline import DualKlineStrategy
from backend.strategy.breakout import BreakoutStrategy
from backend.strategy.base import Signal
from backend.risk.order_validator import OrderValidator
from backend.risk.duplicate_filter import DuplicateOrderFilter
from backend.risk.circuit_breaker import CircuitBreaker
from backend.risk.equity_monitor import EquityMonitor
from backend.execution.order_manager import OrderManager
from backend.logger import logger


@dataclass
class ContractContext:
    """单合约运行时上下文."""
    config: ContractConfig
    kline_mgr: KLineManager
    ema_trend: EmaTrendStrategy
    fixed_sl_tp: FixedSlTpStrategy
    kline_extreme: KlineExtremeStrategy
    dual_kline: DualKlineStrategy
    breakout: BreakoutStrategy
    # 当前持仓方向: 'long' | 'short' | ''
    position_direction: str = ""
    # 最近一次开仓的成交价（用于止损初始化）
    last_open_price: float = 0.0


class TradingEngine:
    """交易引擎核心."""

    def __init__(self, config_manager: ConfigManager) -> None:
        self._cfg = config_manager
        cfg = config_manager.config

        # ---------- CTP 接口 ----------
        ctp = cfg.ctp
        self._md_api = MdApi(
            md_front=ctp.md_front,
            broker_id=ctp.broker_id,
            user_id=ctp.user_id,
            password=ctp.password,
            flow_path=ctp.flow_path + "md/",
        )
        self._td_api = TdApi(
            td_front=ctp.td_front,
            broker_id=ctp.broker_id,
            user_id=ctp.user_id,
            password=ctp.password,
            app_id=ctp.app_id,
            auth_code=ctp.auth_code,
            flow_path=ctp.flow_path + "td/",
        )

        # ---------- 风控组件 ----------
        risk = cfg.risk
        self._validator = OrderValidator(max_volume_per_order=risk.max_volume_per_order)
        self._dup_filter = DuplicateOrderFilter(risk.duplicate_order_window)
        self._circuit_breaker = CircuitBreaker()
        self._equity_monitor = EquityMonitor(risk.equity_sl_ratio, risk.equity_tp_ratio)

        # ---------- 行情处理 ----------
        self._tick_processor = TickProcessor()

        # ---------- 订单管理器 ----------
        self._order_mgr = OrderManager(
            self._td_api, self._validator, self._dup_filter, self._circuit_breaker,
            self._tick_processor,
        )

        # ---------- 合约上下文 ----------
        self._contexts: dict[str, ContractContext] = {}

        # ---------- 异步队列 ----------
        self._tick_queue: asyncio.Queue[TickData] = asyncio.Queue(maxsize=10000)
        self._td_event_queue: asyncio.Queue[TdEventData] = asyncio.Queue(maxsize=1000)

        # ---------- Kill Switch ----------
        self._paused: bool = False            # 暂停所有策略
        self._open_blocked: bool = False      # 禁止开仓
        self._force_stopped: bool = False     # 强制阻断所有交易

        # ---------- 运行状态 ----------
        self._running = False
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------------ #
    # 初始化                                                               #
    # ------------------------------------------------------------------ #

    def _init_contracts(self) -> None:
        strategy_cfg = self._cfg.strategy
        for contract in self._cfg.contracts:
            iid = contract.instrument_id

            # 熔断器注册
            self._circuit_breaker.register(
                iid,
                contract.max_orders_per_day,
                contract.max_cancels_per_day,
                contract.order_alert_ratio,
            )

            # K线管理器
            is_cffex = contract.exchange_id.upper() == "CFFEX"
            kline_mgr = KLineManager(
                instrument_id=iid,
                period_minutes=contract.period,
                ema_periods=self._cfg.config.contract_defaults.ema_periods,
                market_type=contract.market_type,
                is_cffex=is_cffex,
                on_bar_finished=self._on_bar_finished,
            )
            self._tick_processor.register(
                kline_mgr,
                exchange_id=contract.exchange_id,
                market_type=contract.market_type,
            )

            # 止损策略三选一（与 VBA P3RT 参数对应）
            # stop_loss_mode: none / fixed / kline_extreme / dual_kline
            sl_mode = contract.stop_loss_mode

            fixed_sl_tp = FixedSlTpStrategy(
                stop_loss_ticks=strategy_cfg.fixed_sl_tp.stop_loss_ticks,
                take_profit_ticks=strategy_cfg.fixed_sl_tp.take_profit_ticks,
            )
            fixed_sl_tp.enabled = (sl_mode == "fixed")

            kline_extreme = KlineExtremeStrategy()
            kline_extreme.enabled = (sl_mode == "kline_extreme")

            dual_kline = DualKlineStrategy()
            dual_kline.enabled = (sl_mode == "dual_kline")

            # 开仓策略
            ema_trend = EmaTrendStrategy(
                double_confirm=strategy_cfg.ema_trend.double_confirm,
                auto_open=strategy_cfg.ema_trend.auto_open,
            )
            ema_trend.enabled = strategy_cfg.ema_trend.enabled

            breakout = BreakoutStrategy()
            breakout.enabled = strategy_cfg.breakout.enabled
            breakout.buy_target = strategy_cfg.breakout.target_price
            breakout.sell_target = strategy_cfg.breakout.target_price

            ctx = ContractContext(
                config=contract,
                kline_mgr=kline_mgr,
                ema_trend=ema_trend,
                fixed_sl_tp=fixed_sl_tp,
                kline_extreme=kline_extreme,
                dual_kline=dual_kline,
                breakout=breakout,
            )
            self._contexts[iid] = ctx
            logger.system(f"[Engine] 合约已注册: {iid}")

    # ------------------------------------------------------------------ #
    # 生命周期                                                             #
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        loop = asyncio.get_event_loop()
        self._md_api.set_loop(loop, self._tick_queue)
        self._td_api.set_loop(loop, self._td_event_queue)
        logger.set_loop(loop)

        self._init_contracts()

        self._td_api.connect()
        self._md_api.connect()

        self._running = True
        self._tasks = [
            asyncio.create_task(self._tick_loop(), name="tick_loop"),
            asyncio.create_task(self._td_event_loop(), name="td_event_loop"),
            asyncio.create_task(self._account_poll_loop(), name="account_poll"),
        ]
        await self._order_mgr.start_watchdog()
        logger.system("[Engine] 交易引擎已启动")

    async def stop(self) -> None:
        self._running = False
        await self._order_mgr.stop_watchdog()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._md_api.disconnect()
        self._td_api.disconnect()
        logger.system("[Engine] 交易引擎已停止")

    # ------------------------------------------------------------------ #
    # 主处理循环                                                           #
    # ------------------------------------------------------------------ #

    async def _tick_loop(self) -> None:
        """消费 Tick 队列."""
        while self._running:
            try:
                tick = await asyncio.wait_for(self._tick_queue.get(), timeout=1.0)
                self._tick_processor.process(tick)
                # Tick 级别止损止盈 + 日终清仓检查
                ctx = self._contexts.get(tick.instrument_id)
                if ctx:
                    await self._check_tick_strategies(tick, ctx)
                    await self._check_end_of_day_close(tick, ctx)
            except asyncio.TimeoutError:
                continue
            except Exception as e:
                logger.error(f"[Engine] tick_loop 异常: {e}")

    async def _td_event_loop(self) -> None:
        """消费交易事件队列."""
        while self._running:
            try:
                event = await asyncio.wait_for(self._td_event_queue.get(), timeout=1.0)
                await self._handle_td_event(event)
            except asyncio.TimeoutError:
                continue
            except Exception as e:
                logger.error(f"[Engine] td_event_loop 异常: {e}")

    async def _account_poll_loop(self) -> None:
        """定期查询账户权益."""
        while self._running:
            await asyncio.sleep(5)
            if self._td_api.is_logged_in:
                self._td_api.query_account()

    # ------------------------------------------------------------------ #
    # K线完成回调 (由 KLineManager 在 tick_loop 中调用, 已在事件循环内)    #
    # ------------------------------------------------------------------ #

    def _on_bar_finished(self, mgr: KLineManager) -> None:
        ctx = self._contexts.get(mgr.instrument_id)
        if ctx is None:
            return
        asyncio.ensure_future(self._process_bar_signals(ctx))

    async def _process_bar_signals(self, ctx: ContractContext) -> None:
        """K线收盘时依次运行策略."""
        if self._paused or self._force_stopped:
            return

        mgr = ctx.kline_mgr
        config = ctx.config

        # ---- 策略五先更新状态 (需知道策略三是否开启) ----
        ctx.breakout.set_kline_extreme_state(ctx.kline_extreme.enabled)

        for strategy in (ctx.ema_trend, ctx.breakout):
            signal = strategy.on_bar(mgr)
            if signal != Signal.NONE:
                await self._execute_signal(signal, ctx)
                break  # 同一 K 线只执行一个开仓策略

    async def _check_end_of_day_close(self, tick: TickData, ctx: ContractContext) -> None:
        """日终清仓: 日盘收盘前 N 秒强制平仓并禁止再开仓.

        仅在日盘下午收盘（15:00）前触发，夜盘结束不做清仓。
        """
        if self._paused or self._force_stopped:
            return
        if not ctx.config.end_of_day_close.enabled:
            return
        if not ctx.position_direction:
            return

        try:
            h, m, s = map(int, tick.update_time.split(":"))
        except Exception:
            return

        total_sec = h * 3600 + m * 60 + s
        sb = self._cfg.config.risk.end_of_day_seconds_before_close

        # 日盘收盘: 15:00:00，所有合约统一
        if 15 * 3600 - sb <= total_sec < 15 * 3600:
            logger.trade(f"[Engine] 日终清仓: {tick.instrument_id} {tick.update_time}")
            await self._trigger_eod_close(ctx)

    async def _trigger_eod_close(self, ctx: ContractContext) -> None:
        if ctx.position_direction == "long":
            await self._execute_signal(Signal.CLOSE_LONG, ctx)
        elif ctx.position_direction == "short":
            await self._execute_signal(Signal.CLOSE_SHORT, ctx)
        self.block_open(True)  # 收盘前禁止再开仓

    async def _check_tick_strategies(self, tick: TickData, ctx: ContractContext) -> None:
        """每 Tick 检查止损止盈策略."""
        if self._paused or self._force_stopped:
            return
        mgr = ctx.kline_mgr

        for strategy in (ctx.fixed_sl_tp, ctx.kline_extreme, ctx.dual_kline):
            signal = strategy.on_tick(tick, mgr)
            if signal != Signal.NONE:
                await self._execute_signal(signal, ctx)
                break

    # ------------------------------------------------------------------ #
    # 信号执行                                                             #
    # ------------------------------------------------------------------ #

    async def _execute_signal(self, signal: str, ctx: ContractContext) -> None:
        if self._force_stopped:
            return
        if signal in (Signal.OPEN_LONG, Signal.OPEN_SHORT) and self._open_blocked:
            logger.monitor(f"[Engine] 开仓权限已禁止, 忽略 {signal}", "warning")
            return

        cfg = ctx.config
        iid = cfg.instrument_id
        exchange_id = cfg.exchange_id
        instrument_info = self._td_api.get_instrument(iid)
        if instrument_info is None:
            return
        price_tick = instrument_info.price_tick
        defaults = self._cfg.config.contract_defaults
        offset_ticks = defaults.price_offset

        # 获取最新成交价作为基准
        last_price = self._get_last_price(iid)
        if last_price is None:
            return

        mode = self._cfg.config.server.mode
        volume = cfg.open_volume

        if signal == Signal.OPEN_LONG:
            # align_price 保证浮点精度，使报单价格严格符合 price_tick 整数倍
            price = align_price(last_price + offset_ticks * price_tick, price_tick)
            order_ref = self._order_mgr.send_order(
                iid, exchange_id, DIRECTION_BUY, OFFSET_OPEN,
                price, volume, defaults.resend_timeout,
            )
            if order_ref:
                # 记录预期开仓方向（成交回调时才真正初始化止损）
                ctx.position_direction = "long"
                logger.trade(f"[Engine] 开多报单: {iid} 价={price} 量={volume}")

        elif signal == Signal.OPEN_SHORT:
            price = align_price(last_price - offset_ticks * price_tick, price_tick)
            order_ref = self._order_mgr.send_order(
                iid, exchange_id, DIRECTION_SELL, OFFSET_OPEN,
                price, volume, defaults.resend_timeout,
            )
            if order_ref:
                ctx.position_direction = "short"
                logger.trade(f"[Engine] 开空报单: {iid} 价={price} 量={volume}")

        elif signal == Signal.CLOSE_LONG:
            price = align_price(last_price - offset_ticks * price_tick, price_tick)
            self._close_position(ctx, DIRECTION_SELL, price)

        elif signal == Signal.CLOSE_SHORT:
            price = align_price(last_price + offset_ticks * price_tick, price_tick)
            self._close_position(ctx, DIRECTION_BUY, price)

    def _close_position(self, ctx: ContractContext, direction: str, price: float) -> None:
        iid = ctx.config.instrument_id
        exchange_id = ctx.config.exchange_id
        pos_dir = "2" if direction == DIRECTION_SELL else "3"  # PosiDirection
        pos = self._td_api.get_position(iid, pos_dir)
        if pos is None or pos.total_volume == 0:
            ctx.position_direction = ""
            return
        resend_timeout = self._cfg.config.contract_defaults.resend_timeout
        if pos.yesterday_volume > 0:
            self._order_mgr.send_order(
                iid, exchange_id, direction,
                resolve_close_offset(exchange_id, is_today=False),
                price, pos.yesterday_volume, resend_timeout,
            )
        if pos.today_volume > 0:
            self._order_mgr.send_order(
                iid, exchange_id, direction,
                resolve_close_offset(exchange_id, is_today=True),
                price, pos.today_volume, resend_timeout,
            )
        ctx.position_direction = ""
        ctx.kline_extreme.deactivate()
        ctx.dual_kline.deactivate()
        ctx.fixed_sl_tp.clear()
        logger.trade(f"[Engine] 平仓信号执行: {iid}")

    # ------------------------------------------------------------------ #
    # 交易事件处理                                                         #
    # ------------------------------------------------------------------ #

    async def _handle_td_event(self, event: TdEventData) -> None:
        if event.event_type == TdEvent.LOGGED_IN:
            # 登录成功后: 查询合约信息、账户、持仓
            # CTP 查询流控: 整个会话每秒只能发 1 次查询请求，必须逐个间隔发送
            for contract in self._cfg.contracts:
                self._td_api.query_instrument(contract.instrument_id)
                await asyncio.sleep(1.1)
            self._td_api.query_account()
            await asyncio.sleep(1.1)
            self._td_api.query_position()
            # 订阅行情 (ReqMarketData 无严苛流控，可批量发送)
            ids = [c.instrument_id for c in self._cfg.contracts]
            self._md_api.subscribe(ids)

        elif event.event_type == TdEvent.ACCOUNT_UPDATE:
            account: AccountInfo = event.data
            # 初始化权益监控 (首次或每日开盘)
            if self._equity_monitor._pre_balance == 0:
                self._equity_monitor.init_daily(account.pre_balance)
            # 实时检查权益
            if self._equity_monitor.check(account.balance):
                # 联动封锁开仓，防止平仓后策略再次开仓形成死循环
                self.block_open(True)
                await self._emergency_close_all()

        elif event.event_type == TdEvent.ORDER_UPDATE:
            self._order_mgr.on_order_update(event.data)

        elif event.event_type == TdEvent.TRADE:
            # 成交回调：根据实际成交价初始化止损止盈（对应 VBA ctp_OnTrade 逻辑）
            self._on_trade_fill(event.data)

        elif event.event_type == TdEvent.DISCONNECTED:
            logger.monitor("[Engine] 交易通道断连", "warning")

    # ------------------------------------------------------------------ #
    # Kill Switch / 紧急控制                                               #
    # ------------------------------------------------------------------ #

    def pause_strategies(self, pause: bool) -> None:
        self._paused = pause
        logger.system(f"[KillSwitch] 策略{'暂停' if pause else '恢复'}")

    def block_open(self, block: bool) -> None:
        self._open_blocked = block
        logger.system(f"[KillSwitch] 开仓权限{'禁止' if block else '恢复'}")

    async def cancel_all(self) -> None:
        """一键全撤."""
        pending = dict(self._order_mgr._pending)
        for order_ref, p in pending.items():
            order = self._td_api.get_order(order_ref)
            if order:
                self._td_api.cancel_order(order)
        logger.system("[KillSwitch] 一键全撤已执行")

    async def emergency_close_all(self) -> None:
        """强制全平所有合约."""
        await self._emergency_close_all()
        logger.system("[KillSwitch] 强制全平已执行")

    async def force_stop(self) -> None:
        """强制阻断所有交易指令并登出."""
        self._force_stopped = True
        await self.cancel_all()
        await self._emergency_close_all()
        logger.system("[KillSwitch] 强制阻断并登出")

    async def _emergency_close_all(self) -> None:
        for ctx in self._contexts.values():
            self._order_mgr.close_all_market(
                ctx.config.instrument_id, ctx.config.exchange_id
            )

    # ------------------------------------------------------------------ #
    # 日内状态重置                                                          #
    # ------------------------------------------------------------------ #

    def reset_daily(self) -> None:
        """日终参数全量重置，由调度器在白盘登出(15:03)后调用，每个交易日仅执行一次。

        调用时机说明：
          白盘登出(15:03) → force_stop() → reset_daily()   ← 唯一重置点
          夜盘登录(20:50) → 不重置，以干净状态直接开始
          夜盘登出(02:40) → 仅 force_stop()，不重置
          白盘登录(08:50) → 不重置（夜盘与白盘同属一个 CTP 交易日）

        这样无论品种有无夜盘、是否跨周末/假日，参数都在日盘结束后统一归零。
        权益止损基准（pre_balance）在首次收到账户数据时自动初始化，无需手动传入。
        """
        # ---- Tick / K线状态 ----
        self._tick_processor.reset_daily()
        self._md_api.reset_first_tick()

        # ---- 风控计数器 ----
        self._circuit_breaker.reset_daily()
        self._dup_filter.reset_daily()
        self._equity_monitor.reset_daily()

        # ---- 挂单缓存 ----
        # 前一 session 的挂单在登出后已失效，清空本地追踪记录
        self._order_mgr._pending.clear()

        # ---- CTP 内部订单 / 持仓缓存 ----
        # 持仓将在登录后重新查询填充，先清空避免读到昨日残留
        self._td_api._orders.clear()
        self._td_api._positions.clear()

        # ---- 各合约策略状态 ----
        for ctx in self._contexts.values():
            ctx.position_direction = ""
            ctx.last_open_price = 0.0
            ctx.ema_trend.reset()
            ctx.fixed_sl_tp.reset()
            ctx.kline_extreme.reset()
            ctx.dual_kline.reset()
            ctx.breakout.reset()

        # ---- Kill Switch 状态 ----
        self._force_stopped = False
        self._paused = False
        self._open_blocked = False

        logger.system("[Engine] 日内状态全量重置完成")

    # ------------------------------------------------------------------ #
    # 成交回调：初始化止损止盈                                              #
    # ------------------------------------------------------------------ #

    def _on_trade_fill(self, trade: "TradeData") -> None:
        """开仓成交后根据实际成交价初始化止损止盈（对应 VBA ctp_OnTrade）.

        VBA 逻辑:
          开多成交:
            col9 (固定止损价) = TradePrice - SLRang * PriceTick
            col10 (K线极值止损价) = min(上根K线低点, 当前K线低点)
                                    若 col9 > col10, 取 col9（固定止损优先）
            col13 (止盈价) = TradePrice + TPRang * PriceTick
          开空成交:
            col11 = TradePrice + SLRang * PriceTick
            col12 = max(上根K线高点, 当前K线高点)
                    若 col11 < col12, 取 col11
            col14 = TradePrice - TPRang * PriceTick
        """
        from backend.ctp.constants import OFFSET_OPEN
        if trade.offset != OFFSET_OPEN:
            return

        ctx = self._contexts.get(trade.instrument_id)
        if ctx is None:
            return

        instrument_info = self._td_api.get_instrument(trade.instrument_id)
        if instrument_info is None:
            return

        price_tick = instrument_info.price_tick
        fill_price = trade.price
        direction = trade.direction
        mgr = ctx.kline_mgr
        sl_cfg = self._cfg.strategy.fixed_sl_tp

        ctx.last_open_price = fill_price

        if direction == DIRECTION_BUY:
            # 固定止损止盈
            sl_ticks = sl_cfg.stop_loss_ticks
            tp_ticks = sl_cfg.take_profit_ticks
            ctx.fixed_sl_tp.set_entry(fill_price, "long", price_tick)

            # K线极值止损初始化（取上根K线低点和当前K线低点的最小值）
            last_bar = mgr.last_bar
            curr_bar = mgr.current_bar
            kline_sl = last_bar.low if last_bar else fill_price
            if curr_bar:
                kline_sl = min(kline_sl, curr_bar.low)
            # 如果固定止损价更高，取固定止损（VBA 原逻辑）
            if sl_ticks > 0:
                fixed_sl = fill_price - sl_ticks * price_tick
                if fixed_sl > kline_sl:
                    kline_sl = fixed_sl
            ctx.kline_extreme._kline_sl_price = kline_sl

            # 激活止损策略
            ctx.kline_extreme.activate("long")
            ctx.dual_kline.activate("long")
            logger.trade(
                f"[Engine] 开多成交: {trade.instrument_id} "
                f"价={fill_price} K线极值止损={kline_sl:.2f}"
            )
        else:
            # DIRECTION_SELL -> 开空
            ctx.fixed_sl_tp.set_entry(fill_price, "short", price_tick)

            last_bar = mgr.last_bar
            curr_bar = mgr.current_bar
            kline_sl = last_bar.high if last_bar else fill_price
            if curr_bar:
                kline_sl = max(kline_sl, curr_bar.high)
            if sl_cfg.stop_loss_ticks > 0:
                fixed_sl = fill_price + sl_cfg.stop_loss_ticks * price_tick
                if fixed_sl < kline_sl:
                    kline_sl = fixed_sl
            ctx.kline_extreme._kline_sl_price = kline_sl

            ctx.kline_extreme.activate("short")
            ctx.dual_kline.activate("short")
            logger.trade(
                f"[Engine] 开空成交: {trade.instrument_id} "
                f"价={fill_price} K线极值止损={kline_sl:.2f}"
            )

    # ------------------------------------------------------------------ #
    # 辅助                                                                 #
    # ------------------------------------------------------------------ #

    def _get_last_price(self, instrument_id: str) -> float | None:
        """获取合约最新价（委托定价基准）."""
        return self._tick_processor.get_last_price(instrument_id)

    def get_status_snapshot(self) -> dict:
        """返回给前端的状态快照."""
        td = self._td_api
        snapshot: dict = {
            "trading_day": td.trading_day,
            "is_connected": td.is_logged_in,
            "mode": self._cfg.config.server.mode,
            "paused": self._paused,
            "open_blocked": self._open_blocked,
            "force_stopped": self._force_stopped,
            "account": None,
            "contracts": [],
        }
        if td.account:
            acc = td.account
            snapshot["account"] = {
                "balance": acc.balance,
                "pre_balance": acc.pre_balance,
                "available": acc.available,
                "margin": acc.margin,
                "close_profit": acc.close_profit,
                "position_profit": acc.position_profit,
            }
        for iid, ctx in self._contexts.items():
            mgr = ctx.kline_mgr
            bar = mgr.last_bar
            snapshot["contracts"].append({
                "instrument_id": iid,
                "position": ctx.position_direction,
                "ema": mgr.get_ema_values(),
                "last_bar": {
                    "open": bar.open, "high": bar.high,
                    "low": bar.low, "close": bar.close,
                } if bar else None,
                "breaker": self._circuit_breaker.get_stats(iid),
                "dup_order_count": self._dup_filter.get_dup_count(iid),
            })
        return snapshot
