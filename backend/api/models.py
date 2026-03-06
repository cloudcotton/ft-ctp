"""REST API 请求/响应数据模型."""
from __future__ import annotations

from typing import Any
from pydantic import BaseModel


class ConfigUpdateRequest(BaseModel):
    """Excel 前端推送的参数热更新请求."""
    strategy: dict[str, Any] | None = None
    risk: dict[str, Any] | None = None
    contracts: list[dict[str, Any]] | None = None


class KillSwitchRequest(BaseModel):
    action: str  # pause | resume | block_open | unblock_open | cancel_all | close_all | force_stop


class ApiResponse(BaseModel):
    ok: bool
    msg: str = ""
    data: Any = None
