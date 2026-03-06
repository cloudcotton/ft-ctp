"""CTP 常量定义."""

# 买卖方向
DIRECTION_BUY = '0'   # 买
DIRECTION_SELL = '1'  # 卖

# 开平标志
OFFSET_OPEN = '0'           # 开仓
OFFSET_CLOSE = '1'          # 平仓
OFFSET_CLOSE_TODAY = '3'    # 平今
OFFSET_CLOSE_YESTERDAY = '4'  # 平昨

# 报单价格类型
ORDER_PRICE_ANY = '1'    # 市价
ORDER_PRICE_LIMIT = '2'  # 限价

# 报单状态
ORDER_STATUS_ALL_TRADED = '0'             # 全部成交
ORDER_STATUS_PART_TRADED_QUEUING = '1'    # 部分成交还在队列
ORDER_STATUS_PART_TRADED_NOT_QUEUING = '2' # 部分成交不在队列
ORDER_STATUS_NO_TRADE_QUEUING = '3'       # 未成交还在队列
ORDER_STATUS_NO_TRADE_NOT_QUEUING = '4'   # 未成交不在队列
ORDER_STATUS_CANCELED = '5'              # 已撤销

# 投机套保标志
HEDGE_SPECULATION = '1'  # 投机
HEDGE_ARBITRAGE = '2'    # 套利
HEDGE_HEDGE = '3'        # 套保

# 有效期类型
TIME_CONDITION_IOC = '1'  # 立即完成否则撤销
TIME_CONDITION_GFD = '3'  # 当日有效

# 成交量类型
VOLUME_CONDITION_AV = '1'  # 任何数量
VOLUME_CONDITION_MV = '2'  # 最小数量

# 强平原因
FORCE_CLOSE_NOT = '0'  # 非强平

# 触发条件
CONTINGENT_IMMEDIATELY = '1'  # 立即

# 交易所
EXCHANGE_SHFE = "SHFE"   # 上期所
EXCHANGE_DCE = "DCE"     # 大商所
EXCHANGE_CZCE = "CZCE"   # 郑商所
EXCHANGE_CFFEX = "CFFEX" # 中金所
EXCHANGE_INE = "INE"     # 上期能源
EXCHANGE_GFEX = "GFEX"  # 广期所

# 支持"平今/平昨"区分指令的交易所（上期所、上期能源）
# 其余交易所（DCE/CZCE/CFFEX/GFEX）只接受标准 OFFSET_CLOSE，发平今/平昨会报错单
_SHFE_LIKE: frozenset[str] = frozenset({"SHFE", "INE"})


def resolve_close_offset(exchange_id: str, is_today: bool) -> str:
    """根据交易所和仓位类型返回正确的平仓 Offset 标志.

    上期所/上期能源: 今仓→OFFSET_CLOSE_TODAY, 昨仓→OFFSET_CLOSE_YESTERDAY
    其余交易所:     一律使用 OFFSET_CLOSE（否则 CTP 报错单）
    """
    if exchange_id in _SHFE_LIKE:
        return OFFSET_CLOSE_TODAY if is_today else OFFSET_CLOSE_YESTERDAY
    return OFFSET_CLOSE
