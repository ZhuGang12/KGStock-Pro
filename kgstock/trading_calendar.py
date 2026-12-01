"""A 股交易日历与交易时段工具。

供 /win 价格预测模块判定「今天是否交易日、还剩多少交易分钟、下一个交易日」。
节假日数据源：holiday-cn（国务院公告数据的社区维护镜像，官方结构化 JSON）：
``https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json``，
结构 ``{"days":[{"date":"YYYY-MM-DD","isOffDay":bool}]}``。

对外函数：is_trading_day / next_trading_day / remaining_trading_minutes /
beijing_now；北京时间口径与 a_stock.py 的 _MARKET_TZ（固定 UTC+8）语义一致。
节假日表按年内存缓存（成功才缓存、失败不缓存以便重试），拉取失败降级为
「周一至周五即交易日」并回告警串。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, time as dtime

import pytz
import requests

logger = logging.getLogger(__name__)


_BEIJING_TZ = pytz.timezone("Asia/Shanghai")


def beijing_now() -> datetime:
    """当前北京时间（tz-aware Asia/Shanghai），与主机时区无关。"""
    return datetime.now(_BEIJING_TZ)



_MORNING_OPEN = dtime(9, 30)
_MORNING_CLOSE = dtime(11, 30)
_AFTERNOON_OPEN = dtime(13, 0)
_AFTERNOON_CLOSE = dtime(15, 0)


def _minutes_of(t: dtime) -> int:
    return t.hour * 60 + t.minute


_FULL_DAY_MINUTES = 240
_AFTERNOON_MINUTES = _minutes_of(_AFTERNOON_CLOSE) - _minutes_of(_AFTERNOON_OPEN)


def remaining_trading_minutes(now_cn: datetime) -> int:
    """当日剩余交易分钟数（纯时间算术，返回 0..240，不判交易日）。

    分时段口径：开盘前 → 240；上午盘中 → (11:30−now)+120；午间休市 → 120；
    下午盘中 → 15:00−now；收盘后 → 0。naive datetime 直接抛 ValueError——
    本函数只认北京时间语义，收主机本地时间的 naive 值会静默错位时段。
    非北京时区的 tz-aware 输入（如 UTC）先换算成北京墙上时间再算时段。
    """
    if now_cn.tzinfo is None or now_cn.tzinfo.utcoffset(now_cn) is None:
        raise ValueError("now_cn 必须是 tz-aware 的北京时间 datetime，不接受 naive 时间")
    now_cn = now_cn.astimezone(_BEIJING_TZ)
    m = _minutes_of(now_cn.time())
    open_m = _minutes_of(_MORNING_OPEN)
    lunch_start_m = _minutes_of(_MORNING_CLOSE)
    afternoon_open_m = _minutes_of(_AFTERNOON_OPEN)
    close_m = _minutes_of(_AFTERNOON_CLOSE)
    if m < open_m:
        return _FULL_DAY_MINUTES
    if m < lunch_start_m:
        return (lunch_start_m - m) + _AFTERNOON_MINUTES
    if m < afternoon_open_m:
        return _AFTERNOON_MINUTES
    if m < close_m:
        return close_m - m
    return 0



_HOLIDAY_URL = "https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json"
_HTTP_TIMEOUT = 10

CALENDAR_UNAVAILABLE_WARNING = "节假日日历不可用，按周末口径判断，法定节假日可能误判"

_holiday_cache: dict[int, dict[str, bool]] = {}


def _fetch_holiday_year(year: int) -> dict[str, bool]:
    """抓取某年节假日表，返回 {日期字符串: isOffDay}。

    网络异常 / HTTP 错误 / JSON 结构异常一律向上抛出，由
    _get_holiday_map 统一降级。测试 monkeypatch 本函数注入假数据。
    """
    resp = requests.get(_HOLIDAY_URL.format(year=year), timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()
    days = payload["days"]
    return {str(item["date"]): bool(item["isOffDay"]) for item in days}


def _get_holiday_map(year: int) -> tuple[dict[str, bool] | None, str | None]:
    """取某年节假日表，返回 (表或 None, 告警或 None)。成功才缓存。"""
    cached = _holiday_cache.get(year)
    if cached is not None:
        return cached, None
    try:
        table = _fetch_holiday_year(year)
    except Exception as exc:  # noqa: BLE001 —— 任何失败形状都走同一降级口径
        logger.warning("获取 %s 年节假日日历失败，按周末口径降级: %r", year, exc)
        return None, CALENDAR_UNAVAILABLE_WARNING
    _holiday_cache[year] = table
    return table, None


def is_trading_day(day: date) -> tuple[bool, str | None]:
    """(是否交易日, 日历不可用告警或 None)。

    周六/周日一律 False——**调休补班的周末交易所也不开市**（holiday-cn 里
    isOffDay=false 的周末条目同样不开市），因此周末直接短路返回、不查日历，
    也不必附带降级告警。周一至周五：在表中且 isOffDay=true → False；
    否则 True。日历拉取失败按「工作日即交易日」近似，回告警串。
    """
    if day.weekday() >= 5:
        return False, None
    table, warning = _get_holiday_map(day.year)
    if table is None:
        return True, warning
    if table.get(day.isoformat(), False):
        return False, warning
    return True, warning


def next_trading_day(day: date, max_lookahead: int = 30) -> tuple[date, str | None]:
    """day 之后的第一个交易日；探测期间出现过降级告警则合并回传。

    逐日向后探测至多 max_lookahead 天（跨年自然走次年的节假日表）；
    窗口内找不到即抛 RuntimeError——静默返回错误日期会让下游把预测挂错日期。
    """
    warnings: list[str] = []
    for offset in range(1, max_lookahead + 1):
        candidate = day + timedelta(days=offset)
        ok, warning = is_trading_day(candidate)
        if warning and warning not in warnings:
            warnings.append(warning)
        if ok:
            merged = "；".join(warnings) if warnings else None
            return candidate, merged
    raise RuntimeError(
        f"{day} 之后 {max_lookahead} 天内未找到交易日（max_lookahead 过小或日历异常）"
    )
