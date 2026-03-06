"""程序入口.

用法:
  python -m backend.main [--config path/to/settings.yaml]
"""
from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from backend.config import config_manager
from backend.engine import TradingEngine
from backend.scheduler import TradingScheduler
from backend.api.routes import router
from backend.logger import logger


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="期货程序化交易系统")
    parser.add_argument(
        "--config",
        default="config/settings.yaml",
        help="配置文件路径 (默认: config/settings.yaml)",
    )
    return parser.parse_args()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI 应用生命周期管理."""
    # 启动
    cfg = config_manager.config
    engine = TradingEngine(config_manager)
    scheduler = TradingScheduler(engine)
    scheduler.setup(cfg.schedule)

    app.state.engine = engine
    app.state.config_manager = config_manager

    logger.system("=" * 60)
    logger.system("  期货程序化交易系统 ft-ctp 启动")
    logger.system(f"  模式: {cfg.server.mode}")
    logger.system(f"  合约: {[c.instrument_id for c in cfg.contracts]}")
    logger.system("=" * 60)

    scheduler.start()
    await engine.start()

    yield  # 应用运行中

    # 关闭
    logger.system("[Main] 正在关闭系统...")
    await engine.stop()
    scheduler.stop()
    logger.system("[Main] 系统已安全关闭")


def create_app() -> FastAPI:
    app = FastAPI(
        title="ft-ctp 期货交易系统",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.include_router(router, prefix="/api/v1")
    return app


def main() -> None:
    args = _parse_args()
    try:
        config_manager.load(args.config)
    except FileNotFoundError:
        print(f"[错误] 配置文件未找到: {args.config}")
        sys.exit(1)

    cfg = config_manager.config
    app = create_app()

    uvicorn.run(
        app,
        host=cfg.server.host,
        port=cfg.server.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
