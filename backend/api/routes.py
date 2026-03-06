"""FastAPI 路由定义.

供 Excel VBA 前端通过 HTTP 调用:
  GET  /status          -> 系统状态快照
  POST /config/reload   -> 参数热更新
  POST /killswitch      -> 紧急控制
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from backend.api.models import ConfigUpdateRequest, KillSwitchRequest, ApiResponse
from backend.logger import logger

router = APIRouter()


def _get_engine(request: Request):
    return request.app.state.engine


def _get_config_manager(request: Request):
    return request.app.state.config_manager


@router.get("/status", response_model=ApiResponse)
async def get_status(request: Request):
    """获取系统状态快照 (Excel 轮询调用)."""
    try:
        engine = _get_engine(request)
        snapshot = engine.get_status_snapshot()
        return ApiResponse(ok=True, data=snapshot)
    except Exception as e:
        logger.error(f"[API] /status 异常: {e}")
        return ApiResponse(ok=False, msg=str(e))


@router.post("/config/reload", response_model=ApiResponse)
async def reload_config(request: Request, body: ConfigUpdateRequest):
    """参数热更新 (Excel 前端点击刷新后调用)."""
    try:
        cfg_mgr = _get_config_manager(request)
        update_data = body.model_dump(exclude_none=True)
        cfg_mgr.reload_from_dict(update_data)

        # 将新配置同步到引擎的各策略实例
        engine = _get_engine(request)
        _sync_strategy_config(engine, cfg_mgr)

        logger.system(f"[API] 配置热重载: {list(update_data.keys())}")
        return ApiResponse(ok=True, msg="配置已重载")
    except Exception as e:
        logger.error(f"[API] /config/reload 异常: {e}")
        return ApiResponse(ok=False, msg=str(e))


@router.post("/killswitch", response_model=ApiResponse)
async def kill_switch(request: Request, body: KillSwitchRequest):
    """紧急控制接口."""
    engine = _get_engine(request)
    action = body.action

    try:
        if action == "pause":
            engine.pause_strategies(True)
        elif action == "resume":
            engine.pause_strategies(False)
        elif action == "block_open":
            engine.block_open(True)
        elif action == "unblock_open":
            engine.block_open(False)
        elif action == "cancel_all":
            await engine.cancel_all()
        elif action == "close_all":
            await engine.emergency_close_all()
        elif action == "force_stop":
            await engine.force_stop()
        else:
            return ApiResponse(ok=False, msg=f"未知操作: {action}")

        logger.system(f"[API] KillSwitch: {action}")
        return ApiResponse(ok=True, msg=f"已执行: {action}")
    except Exception as e:
        logger.error(f"[API] /killswitch 异常: {e}")
        return ApiResponse(ok=False, msg=str(e))


@router.get("/health")
async def health():
    return {"status": "ok"}


def _sync_strategy_config(engine, cfg_mgr) -> None:
    """将配置更新同步到各合约的策略实例."""
    s_cfg = cfg_mgr.strategy
    for iid, ctx in engine._contexts.items():
        # 刷新合约配置引用：热重载后 AppConfig 已重建，旧引用失效
        new_contract = cfg_mgr.get_contract(iid)
        if new_contract:
            ctx.config = new_contract
        # 开仓策略
        ctx.ema_trend.enabled = s_cfg.ema_trend.enabled
        ctx.ema_trend.double_confirm = s_cfg.ema_trend.double_confirm
        ctx.ema_trend.auto_open = s_cfg.ema_trend.auto_open

        # 止损策略三选一（stop_loss_mode 决定）
        sl_mode = ctx.config.stop_loss_mode
        ctx.fixed_sl_tp.enabled = (sl_mode == "fixed")
        ctx.fixed_sl_tp.stop_loss_ticks = s_cfg.fixed_sl_tp.stop_loss_ticks
        ctx.fixed_sl_tp.take_profit_ticks = s_cfg.fixed_sl_tp.take_profit_ticks

        ctx.kline_extreme.enabled = (sl_mode == "kline_extreme")
        ctx.dual_kline.enabled = (sl_mode == "dual_kline")

        # 抄底摸顶
        ctx.breakout.enabled = s_cfg.breakout.enabled
        if s_cfg.breakout.target_price != 0.0:
            ctx.breakout.buy_target = s_cfg.breakout.target_price
            ctx.breakout.sell_target = s_cfg.breakout.target_price
