"""按上交所年度公告核对买入冷却，日期使用上海本地日期，调度仍由 OpenClaw 负责。"""

from datetime import date, timedelta


# 各休市区间均含首尾两天，周末即使调休上班也不开市。新年度须核对公告后再加入。
_CLOSED_PERIODS = {
    # https://www.sse.com.cn/disclosure/announcement/general/c/c_20241223_10767108.shtml
    2025: (
        ("01-01", "01-01"), ("01-28", "02-04"), ("04-04", "04-06"),
        ("05-01", "05-05"), ("05-31", "06-02"), ("10-01", "10-08"),
    ),
    # https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml
    2026: (
        ("01-01", "01-03"), ("02-15", "02-23"), ("04-04", "04-06"),
        ("05-01", "05-05"), ("06-19", "06-21"), ("09-25", "09-27"),
        ("10-01", "10-07"),
    ),
    # https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml
    2027: (
        ("01-01", "01-03"), ("02-05", "02-13"), ("04-03", "04-05"),
        ("05-01", "05-05"), ("06-09", "06-09"), ("09-15", "09-15"),
        ("10-01", "10-07"),
    ),
}


# 区分开市、休市和日历缺失，缺失时不可按普通工作日推算。
def is_trading_day(day: date) -> bool | None:
    periods = _CLOSED_PERIODS.get(day.year)
    if periods is None:
        return None
    month_day = day.isoformat()[5:]
    return day.weekday() < 5 and not any(start <= month_day <= end for start, end in periods)


# 跳过连续休市和周末，跨入未知年份时停止回溯。
def previous_trading_day(day: date) -> date | None:
    while day > date.min:
        day -= timedelta(days=1)
        status = is_trading_day(day)
        if status is None:
            return None
        if status:
            return day
    return None
