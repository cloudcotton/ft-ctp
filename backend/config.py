"""系统配置加载与管理."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


# ---------- 数据模型 ----------

class CtpConfig(BaseModel):
    broker_id: str = "9999"
    user_id: str = ""
    password: str = ""
    app_id: str = ""
    auth_code: str = ""
    md_front: str = "tcp://180.168.146.187:10131"
    td_front: str = "tcp://180.168.146.187:10130"
    flow_path: str = "./flow/"


class ScheduleConfig(BaseModel):
    day_login: str = "08:50"
    day_logout: str = "15:03"
    night_login: str = "20:50"
    night_logout: str = "02:40"


class ContractDefaults(BaseModel):
    """全局合约默认参数，适用于所有品种，可在 settings.yaml 中统一设置。"""
    ema_periods: list[int] = Field(default_factory=lambda: [20, 40, 60])
    price_offset: int = 2
    resend_timeout: int = 5


class EndOfDayCloseConfig(BaseModel):
    """每品种日终清仓开关，收盘前触发秒数为系统级参数 RiskConfig.end_of_day_seconds_before_close。"""
    enabled: bool = False


class ContractConfig(BaseModel):
    instrument_id: str
    exchange_id: str
    # K线周期（每品种独立，分钟数）
    period: int = 5
    max_orders_per_day: int = 500
    max_cancels_per_day: int = 400
    order_alert_ratio: float = 0.8
    # 夜盘分类（集合竞价统一 20:55-21:00，GFEX/CFFEX 全品种无夜盘）:
    #   0 = 无夜盘（CFFEX/GFEX 全部、纯农产品等）
    #   1 = 23:00 收盘（DCE全部夜盘品种、CZCE全部夜盘品种、
    #                   SHFE非金属: 螺纹钢/热卷/橡胶/沥青/燃料油/纸浆等、
    #                   INE: 20号胶/低硫燃料油）
    #   3 = 01:00 收盘（SHFE有色: 铜/铝/锌/铅/镍/锡/氧化铝/不锈钢、INE国际铜）
    #   4 = 02:30 收盘（SHFE贵金属: 黄金/白银、INE原油）
    market_type: int = 0
    # 止损策略: none/fixed/kline_extreme/dual_kline
    stop_loss_mode: str = "none"
    # 开仓手数
    open_volume: int = 1
    # 日终清仓（每品种独立配置）
    end_of_day_close: EndOfDayCloseConfig = Field(default_factory=EndOfDayCloseConfig)


class EmaTrendConfig(BaseModel):
    enabled: bool = True
    double_confirm: bool = False
    auto_open: bool = True


class FixedSlTpConfig(BaseModel):
    enabled: bool = False
    stop_loss_ticks: int = 0
    take_profit_ticks: int = 0


class KlineExtremeConfig(BaseModel):
    enabled: bool = False


class DualKlineConfig(BaseModel):
    enabled: bool = False


class BreakoutConfig(BaseModel):
    enabled: bool = False
    target_price: float = 0.0


class StrategyConfig(BaseModel):
    ema_trend: EmaTrendConfig = Field(default_factory=EmaTrendConfig)
    fixed_sl_tp: FixedSlTpConfig = Field(default_factory=FixedSlTpConfig)
    kline_extreme: KlineExtremeConfig = Field(default_factory=KlineExtremeConfig)
    dual_kline: DualKlineConfig = Field(default_factory=DualKlineConfig)
    breakout: BreakoutConfig = Field(default_factory=BreakoutConfig)


class RiskConfig(BaseModel):
    equity_sl_ratio: float = -0.05
    equity_tp_ratio: float = 0.10
    # 日终清仓: 收盘前多少秒触发（全局统一）
    end_of_day_seconds_before_close: int = 60
    duplicate_order_window: float = 1.0
    # 单笔开仓最大手数（防乌龙指，平仓单不受限）
    max_volume_per_order: int = 20


class LoggingConfig(BaseModel):
    log_dir: str = "./logs"
    level: str = "INFO"


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    mode: str = "simulation"


class AppConfig(BaseModel):
    ctp: CtpConfig = Field(default_factory=CtpConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    contract_defaults: ContractDefaults = Field(default_factory=ContractDefaults)
    contracts: list[ContractConfig] = Field(default_factory=list)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)


# ---------- 配置管理器 ----------

class ConfigManager:
    """线程安全的配置管理器, 支持热重载."""

    _DEFAULT_PATH = Path(__file__).parent.parent / "config" / "settings.yaml"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._config: AppConfig = AppConfig()
        self._config_path: Path = self._DEFAULT_PATH

    def load(self, path: str | Path | None = None) -> None:
        """从 YAML 文件加载配置."""
        p = Path(path) if path else self._DEFAULT_PATH
        with open(p, encoding="utf-8") as f:
            raw: dict[str, Any] = yaml.safe_load(f) or {}
        with self._lock:
            self._config = AppConfig.model_validate(raw)
            self._config_path = p

    def reload_from_dict(self, data: dict[str, Any]) -> None:
        """从字典热重载(来自 Excel 前端 POST 请求)."""
        with self._lock:
            # 深度合并, 只更新传入的字段
            current = self._config.model_dump()
            _deep_merge(current, data)
            self._config = AppConfig.model_validate(current)

    @property
    def config(self) -> AppConfig:
        with self._lock:
            return self._config

    # 快捷访问属性
    @property
    def ctp(self) -> CtpConfig:
        return self.config.ctp

    @property
    def contracts(self) -> list[ContractConfig]:
        return self.config.contracts

    @property
    def strategy(self) -> StrategyConfig:
        return self.config.strategy

    @property
    def risk(self) -> RiskConfig:
        return self.config.risk

    def get_contract(self, instrument_id: str) -> ContractConfig | None:
        for c in self.contracts:
            if c.instrument_id == instrument_id:
                return c
        return None


def _deep_merge(base: dict, override: dict) -> None:
    for k, v in override.items():
        if k in base and isinstance(base[k], dict) and isinstance(v, dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


# 全局单例
config_manager = ConfigManager()
