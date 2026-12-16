
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, time as dtime

import pytz
import requests

logger = logging.getLogger(__name__)


_BEIJING_TZ = pytz.timezone("Asia/Shanghai")


def beijing_now() -> datetime:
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
    resp = requests.get(_HOLIDAY_URL.format(year=year), timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()
    days = payload["days"]
    return {str(item["date"]): bool(item["isOffDay"]) for item in days}


def _get_holiday_map(year: int) -> tuple[dict[str, bool] | None, str | None]:
    cached = _holiday_cache.get(year)
    if cached is not None:
        return cached, None
    try:
        table = _fetch_holiday_year(year)
    except Exception as exc:
        logger.warning("获取 %s 年节假日日历失败，按周末口径降级: %r", year, exc)
        return None, CALENDAR_UNAVAILABLE_WARNING
    _holiday_cache[year] = table
    return table, None


def is_trading_day(day: date) -> tuple[bool, str | None]:
    if day.weekday() >= 5:
        return False, None
    table, warning = _get_holiday_map(day.year)
    if table is None:
        return True, warning
    if table.get(day.isoformat(), False):
        return False, warning
    return True, warning


def next_trading_day(day: date, max_lookahead: int = 30) -> tuple[date, str | None]:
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
