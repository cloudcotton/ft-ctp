"""定时任务调度器.

参数初始化(reset_daily)时机说明:
  - 统一在白盘登出(15:03)后执行，而非登录前。
  - 理由: 有夜盘品种的夜盘与次日白盘属于同一个 CTP 交易日，
    两个 session 之间不应重置；无夜盘品种同理，白盘结束后重置即可。
  - 这样无论品种有无夜盘、是否跨周末/假日，都能保证:
      白盘结束 → 参数归零 → 夜盘/次日白盘以干净状态起步

定时任务安排:
  白盘登录  08:50  周一至周五  — 仅重连，不重置
  白盘登出  15:03  周一至周五  — force_stop + reset_daily
  夜盘登录  20:50  周一至周五  — 仅重连，不重置
  夜盘登出  02:40  周二至周六  — 仅 force_stop，不重置
"""
from __future__ import annotations

from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from backend.logger import logger


class TradingScheduler:
    def __init__(self, engine: "TradingEngine") -> None:  # noqa: F821
        from backend.engine import TradingEngine
        self._engine: TradingEngine = engine
        self._scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")

    def setup(self, cfg: "ScheduleConfig") -> None:  # noqa: F821
        day_h, day_m = map(int, cfg.day_login.split(":"))
        day_oh, day_om = map(int, cfg.day_logout.split(":"))
        night_h, night_m = map(int, cfg.night_login.split(":"))
        night_oh, night_om = map(int, cfg.night_logout.split(":"))

        # 白盘登录 (周一到周五) — 仅触发重连，参数已在上次白盘登出时重置
        self._scheduler.add_job(
            self._login, CronTrigger(
                day_of_week="mon-fri", hour=day_h, minute=day_m, timezone="Asia/Shanghai"
            ), id="day_login",
        )
        # 白盘登出 — force_stop 后执行日终参数重置
        self._scheduler.add_job(
            self._day_logout, CronTrigger(
                day_of_week="mon-fri", hour=day_oh, minute=day_om, timezone="Asia/Shanghai"
            ), id="day_logout",
        )
        # 夜盘登录 (周一到周五) — 仅触发重连，不重置（状态已在当日白盘登出时清零）
        self._scheduler.add_job(
            self._login, CronTrigger(
                day_of_week="mon-fri", hour=night_h, minute=night_m, timezone="Asia/Shanghai"
            ), id="night_login",
        )
        # 夜盘登出 (次日凌晨) — 仅 force_stop，不重置
        # 夜盘与次日白盘同属同一 CTP 交易日，参数将在当日白盘登出时统一重置
        self._scheduler.add_job(
            self._night_logout, CronTrigger(
                day_of_week="tue-sat", hour=night_oh, minute=night_om, timezone="Asia/Shanghai"
            ), id="night_logout",
        )
        logger.system(
            f"[Scheduler] 定时任务已配置: "
            f"白盘 {cfg.day_login}/{cfg.day_logout}, "
            f"夜盘 {cfg.night_login}/{cfg.night_logout}"
        )

    def start(self) -> None:
        self._scheduler.start()
        logger.system("[Scheduler] 调度器已启动")

    def stop(self) -> None:
        self._scheduler.shutdown(wait=False)
        logger.system("[Scheduler] 调度器已停止")

    async def _login(self) -> None:
        """白盘/夜盘登录: 仅记录日志，CTP SDK 自动重连."""
        now = datetime.now()
        logger.system(f"[Scheduler] 定时登录触发: {now.strftime('%H:%M:%S')}")

    async def _day_logout(self) -> None:
        """白盘登出: force_stop + 日终参数重置.

        所有品种统一在此时重置，之后夜盘/次日白盘均以干净状态起步。
        """
        now = datetime.now()
        logger.system(f"[Scheduler] 白盘登出触发: {now.strftime('%H:%M:%S')}")
        await self._engine.force_stop()
        self._engine.reset_daily()
        logger.system("[Scheduler] 日终参数重置完成")

    async def _night_logout(self) -> None:
        """夜盘登出: 仅 force_stop，不重置参数.

        夜盘与次日白盘同属同一 CTP 交易日，参数在当日白盘登出时统一重置。
        """
        now = datetime.now()
        logger.system(f"[Scheduler] 夜盘登出触发: {now.strftime('%H:%M:%S')}")
        await self._engine.force_stop()
