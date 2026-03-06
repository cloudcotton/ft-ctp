"""异步交易日志系统.

按交易日切分文件, 分三类:
  - trade.log    : 所有开平仓动作、委托单号、成交价格
  - system.log   : 定时启停、登录登出、参数热重载
  - monitor.log  : CTP 报错、风控拦截、撤单预警、断连状态
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import date
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path


def _make_handler(log_dir: Path, name: str) -> TimedRotatingFileHandler:
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"{name}.log"
    handler = TimedRotatingFileHandler(
        path,
        when="midnight",
        backupCount=90,
        encoding="utf-8",
    )
    handler.suffix = "%Y%m%d"
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    return handler


class TradeLogger:
    """三分类异步日志."""

    def __init__(self, log_dir: str = "./logs", level: str = "INFO") -> None:
        self._log_dir = Path(log_dir)
        self._level = getattr(logging, level.upper(), logging.INFO)
        self._loop: asyncio.AbstractEventLoop | None = None

        self._trade_logger = self._build("trade")
        self._system_logger = self._build("system")
        self._monitor_logger = self._build("monitor")

        # 同时输出到 stdout
        _stdout = logging.StreamHandler(sys.stdout)
        _stdout.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(message)s", "%H:%M:%S"))
        for lg in (self._trade_logger, self._system_logger, self._monitor_logger):
            lg.addHandler(_stdout)

    def _build(self, name: str) -> logging.Logger:
        lg = logging.getLogger(f"ft.{name}")
        lg.setLevel(self._level)
        lg.propagate = False
        lg.addHandler(_make_handler(self._log_dir, name))
        return lg

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # --- 同步方法 (CTP 回调线程可直接调用) ---

    def trade(self, msg: str) -> None:
        self._trade_logger.info(msg)

    def system(self, msg: str) -> None:
        self._system_logger.info(msg)

    def monitor(self, msg: str, level: str = "info") -> None:
        log_fn = getattr(self._monitor_logger, level.lower(), self._monitor_logger.info)
        log_fn(msg)

    def warning(self, msg: str) -> None:
        self._monitor_logger.warning(msg)

    def error(self, msg: str) -> None:
        self._monitor_logger.error(msg)

    # --- 异步方法 (在事件循环中调用) ---

    async def atrade(self, msg: str) -> None:
        await asyncio.get_event_loop().run_in_executor(None, self.trade, msg)

    async def asystem(self, msg: str) -> None:
        await asyncio.get_event_loop().run_in_executor(None, self.system, msg)

    async def amonitor(self, msg: str, level: str = "info") -> None:
        await asyncio.get_event_loop().run_in_executor(None, self.monitor, msg, level)


# 全局单例
logger = TradeLogger()
