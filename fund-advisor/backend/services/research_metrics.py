"""仅在主动查询时读取白名单基金的单页公开日涨跌，内存计算研究指标。"""
from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import date, datetime
from decimal import Decimal
import json
import re
from threading import Lock
from time import monotonic

import httpx

from backend.services.nav_fetcher import HISTORY_NAV_URL
from backend.services.purchase_channel_service import SHANGHAI
from backend.services.research_pool import RESEARCH_CODES


_PAGE_SIZE = 20
_MAX_BYTES = 128 * 1024
_BATCH_SECONDS = 8.0
_REQUEST_SECONDS = 2.5
_SUCCESS_TTL = 15 * 60
_FAILURE_TTL = 60
_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="research-metrics")
_LOCK = Lock()
_CACHE: dict[str, tuple[float, Future]] = {}


# 缺失或过期时不以零值填充，也不返回异常正文。
def _empty(status: str) -> dict:
    return {"return_20_pct": None, "drawdown_20_pct": None, "as_of": None, "status": status}


# 白名单代码限定在固定 HTTPS 地址的参数内，仅获取一页 JSON，不请求脚本或下一页。
def _fetch_history(code: str, deadline: float) -> dict:
    if code not in RESEARCH_CODES:
        raise ValueError("不支持的研究代码")
    remaining = min(_REQUEST_SECONDS, deadline - monotonic())
    if remaining <= 0:
        raise TimeoutError
    params = {"fundCode": code, "pageIndex": 1, "pageSize": _PAGE_SIZE}
    headers = {"Referer": "https://fund.eastmoney.com/", "Accept": "application/json", "Accept-Encoding": "identity"}
    with httpx.Client(timeout=remaining, follow_redirects=False, trust_env=False) as client:
        with client.stream("GET", HISTORY_NAV_URL, headers=headers, params=params) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                if monotonic() >= deadline:
                    raise TimeoutError
                if len(body) + len(chunk) > _MAX_BYTES:
                    raise ValueError("响应超出单页上限")
                body.extend(chunk)
    return json.loads(body)


# 确认响应身份、净值类型和首屏记录数，不从不完整序列中跳过缺失值凑足天数。
def _history_rows(code: str, payload: dict) -> list:
    data = payload.get("Data")
    if not isinstance(data, dict) or payload.get("ErrCode", 0) not in (0, "0"):
        return []
    if data.get("SYType") == "每万份收益" or payload.get("PageIndex", 1) not in (1, "1"):
        return []
    rows = data.get("LSJZList")
    if not isinstance(rows, list) or len(rows) != _PAGE_SIZE:
        return []
    for record in (payload, data, *rows):
        if not isinstance(record, dict):
            return []
        for field in ("FCODE", "FundCode", "fundCode"):
            if field in record and record[field] != code:
                return []
    return rows


# 日期按最新在前检查。长假可以跨周，不假定所有工作日均开市。
def _calculate_metrics(code: str, payload: dict, today: date) -> dict:
    rows = _history_rows(code, payload)
    if not rows:
        return _empty("incomplete")
    dates, rates = [], []
    for row in rows:
        raw_date = row.get("FSRQ")
        try:
            day = date.fromisoformat(raw_date)
        except (TypeError, ValueError):
            return _empty("invalid_dates")
        if raw_date != day.isoformat() or (dates and not 1 <= (dates[-1] - day).days <= 12):
            return _empty("invalid_dates")
        raw_rate = str(row.get("JZZZL"))
        if not re.fullmatch(r"[+-]?[0-9]{1,3}(?:\.[0-9]{1,8})?", raw_rate):
            return _empty("incomplete")
        rate = Decimal(raw_rate)
        if not -100 < rate < 100:
            return _empty("incomplete")
        dates.append(day)
        rates.append(rate)
    if dates[0] > today or (dates[0] - dates[-1]).days > 40:
        return _empty("invalid_dates")
    if (today - dates[0]).days > 5:
        return _empty("stale")

    # 回撤从第一段期初的 1 开始；分红、拆分等以来源披露的日涨跌为准，绝不拿单位净值相除。
    wealth = peak = Decimal(1)
    drawdown = Decimal(0)
    for rate in reversed(rates):
        wealth *= 1 + rate / 100
        peak = max(peak, wealth)
        drawdown = min(drawdown, wealth / peak - 1)
    return {
        "status": "ok",
        "as_of": dates[0].isoformat(),
        "return_20_pct": float(round((wealth - 1) * 100, 2)),
        "drawdown_20_pct": float(round(drawdown * 100, 2)),
    }


# 超过批次时限不再启动排队请求，单只基金读取失败不影响其余结果。
def _read_metrics(code: str, deadline: float) -> dict:
    try:
        if monotonic() >= deadline:
            return _empty("timeout")
        payload = _fetch_history(code, deadline)
        return _calculate_metrics(code, payload, datetime.now(SHANGHAI).date())
    except (TimeoutError, httpx.TimeoutException):
        return _empty("timeout")
    except Exception:  # 外部响应错误只保留脱敏状态，不向调用方返回异常或网页。
        return _empty("unavailable")


# 每个代码只保留一份任务，合并同进程内的并发查询，失败后短暂冷却。
def _request(code: str, deadline: float) -> Future:
    with _LOCK:
        now = monotonic()
        cached = _CACHE.get(code)
        if cached:
            started, task = cached
            if not task.done():
                return task
            ttl = _SUCCESS_TTL if task.result()["status"] == "ok" else _FAILURE_TTL
            if now - started < ttl:
                return task
        task = _WORKERS.submit(_read_metrics, code, deadline)
        _CACHE[code] = now, task
        return task


# 只处理本次请求中明确出现的研究代码，返回独立副本，禁止跨请求修改缓存。
def get_research_metrics(codes: Iterable[str]) -> dict[str, dict]:
    selected = dict.fromkeys(code for code in codes if isinstance(code, str) and code in RESEARCH_CODES)
    if not selected:
        return {}
    deadline = monotonic() + _BATCH_SECONDS
    tasks = {code: _request(code, deadline) for code in selected}
    done, _ = wait(tasks.values(), timeout=max(0.0, deadline - monotonic()))
    return {
        code: dict(task.result()) if task in done else _empty("timeout")
        for code, task in tasks.items()
    }
