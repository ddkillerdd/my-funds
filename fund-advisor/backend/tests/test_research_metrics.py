"""研究指标的合成测试。所有 HTTP 响应由内存替身生成。"""
from datetime import date, datetime, timedelta
from threading import Event

import httpx
import pytest

from backend.services import research_metrics as metrics


CODE = "007466"
TODAY = date(2026, 9, 9)


# 构造倒序工作日序列，故意让单位净值与披露的日涨跌不同。
def _history(today=TODAY, count=20, code=CODE):
    rows = []
    while len(rows) < count:
        if today.weekday() < 5:
            rows.append({"FSRQ": today.isoformat(), "JZZZL": "0", "DWJZ": str(1 + len(rows))})
        today -= timedelta(days=1)
    return {"Data": {"LSJZList": rows, "FCODE": code}, "ErrCode": 0, "PageIndex": 1}


# 每个测试独享内存缓存，不复用前一个测试的合成结果。
@pytest.fixture(autouse=True)
def _isolated_cache(monkeypatch):
    monkeypatch.setattr(metrics, "_CACHE", {})


# 首个区间下跌计入回撤，以日涨跌复合计算，不使用单位净值。
def test_return_and_drawdown_use_disclosed_daily_rates_only():
    payload = _history()
    rows = payload["Data"]["LSJZList"]
    rows[19]["JZZZL"] = "-25"
    rows[18]["JZZZL"] = "20"
    rows[0]["JZZZL"] = "-10"
    result = metrics._calculate_metrics(CODE, payload, TODAY)
    assert result == {
        "return_20_pct": -19.0, "drawdown_20_pct": -25.0,
        "as_of": TODAY.isoformat(), "status": "ok",
    }


# 两次下跌需从阶段峰值复合计算，不能取两日涨跌幅之和。
def test_drawdown_uses_rolling_peak_and_compounds_losses():
    payload = _history()
    rows = payload["Data"]["LSJZList"]
    rows[10]["JZZZL"] = "20"
    rows[9]["JZZZL"] = "-10"
    rows[8]["JZZZL"] = "-10"
    assert metrics._calculate_metrics(CODE, payload, TODAY)["drawdown_20_pct"] == -19
    flat = metrics._calculate_metrics(CODE, _history(), TODAY)
    assert flat["return_20_pct"] == flat["drawdown_20_pct"] == 0


# 日涨跌缺失时不得回退到单位净值或从更早日期补足天数。
@pytest.mark.parametrize("rate", [None, "", "--", "NaN", "inf", "0.3%", True, -100, 101])
def test_missing_or_invalid_rate_does_not_silently_impute(rate):
    payload = _history()
    payload["Data"]["LSJZList"][16]["JZZZL"] = rate
    assert metrics._calculate_metrics(CODE, payload, TODAY) == metrics._empty("incomplete")


# 日期乱序、重复、错位、明显断档、陈旧或超前都不能出数。
@pytest.mark.parametrize("case", ["bad", "duplicate", "reverse", "gap", "sparse", "future", "stale"])
def test_date_checks(case):
    payload = _history()
    rows = payload["Data"]["LSJZList"]
    if case == "bad":
        rows[1]["FSRQ"] = "日期待核"
    elif case == "duplicate":
        rows[1]["FSRQ"] = rows[0]["FSRQ"]
    elif case == "reverse":
        rows[1], rows[2] = rows[2], rows[1]
    elif case == "gap":
        for row in rows[18:]:
            row["FSRQ"] = (date.fromisoformat(row["FSRQ"]) - timedelta(days=13)).isoformat()
    elif case == "sparse":
        for index, row in enumerate(rows):
            row["FSRQ"] = (TODAY - timedelta(days=3 * index)).isoformat()
    elif case == "future":
        payload = _history(TODAY + timedelta(days=1))
    elif case == "stale":
        payload = _history(TODAY - timedelta(days=7))
    result = metrics._calculate_metrics(CODE, payload, TODAY)
    assert result == metrics._empty("stale" if case == "stale" else "invalid_dates")


# 来源身份、净值类型或返回数量不可靠时禁止推断。
def test_wrong_fund_type_page_or_short_history():
    money_fund = _history()
    money_fund["Data"]["SYType"] = "每万份收益"
    for payload in (_history(count=19), _history(count=21), _history(code="000001"), money_fund,
                    dict(_history(), PageIndex=2), dict(_history(), ErrCode=1)):
        assert metrics._calculate_metrics(CODE, payload, TODAY) == metrics._empty("incomplete")


# 固定请求范围，无重试、翻页或重定向，超限响应和脚本均不参与计算。
@pytest.mark.parametrize("kind", ["valid", "redirect", "large", "script", "transport_error"])
def test_single_request_and_response_boundaries(monkeypatch, kind):
    calls = []
    original = httpx.Client

    # 此替身只接受预期的 HTTPS 请求，绝不转发外网。
    def handler(request):
        calls.append(request)
        if kind == "redirect":
            return httpx.Response(302, headers={"location": "https://example.invalid"})
        if kind == "large":
            return httpx.Response(200, content=b"x" * (metrics._MAX_BYTES + 1))
        if kind == "script":
            return httpx.Response(200, content=b"var Data_netWorthTrend = [];")
        if kind == "transport_error":
            raise httpx.ConnectError("不可回显的调试信息")
        return httpx.Response(200, json=_history(datetime.now(metrics.SHANGHAI).date()))

    # 强制使用内存传输层。
    def client(**kwargs):
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(metrics.httpx, "Client", client)
    result = metrics.get_research_metrics([CODE, CODE, "999999", "https://example.invalid", [], None])
    assert list(result) == [CODE]
    assert len(calls) == 1 and calls[0].method == "GET"
    assert calls[0].url.host == "api.fund.eastmoney.com" and calls[0].url.scheme == "https"
    assert dict(calls[0].url.params) == {"fundCode": CODE, "pageIndex": "1", "pageSize": "20"}
    assert (result[CODE]["status"] == "ok") == (kind == "valid")
    assert "调试信息" not in str(result)


# 成功和失败分别缓存，返回副本不可修改共享结果，异常后不得继续沿用旧指标。
def test_cache_ttl_and_failure_cooldown(monkeypatch):
    clock, calls = [0.0], []

    # 第一次正常，之后始终模拟来源超时。
    def fetch(code, deadline):
        calls.append(code)
        if len(calls) > 1:
            raise TimeoutError
        return _history(datetime.now(metrics.SHANGHAI).date())

    monkeypatch.setattr(metrics, "_fetch_history", fetch)
    monkeypatch.setattr(metrics, "monotonic", lambda: clock[0])
    metrics.get_research_metrics([CODE])[CODE]["status"] = "changed"
    clock[0] += 899
    assert metrics.get_research_metrics([CODE])[CODE]["status"] == "ok" and len(calls) == 1
    clock[0] += 1
    assert metrics.get_research_metrics([CODE])[CODE] == metrics._empty("timeout")
    clock[0] += 59
    metrics.get_research_metrics([CODE])
    assert len(calls) == 2
    clock[0] += 1
    metrics.get_research_metrics([CODE])
    assert len(calls) == 3


# 两个工作线程阻塞时其余任务不得在批次超期后补发请求。
def test_batch_timeout_and_inflight_deduplication(monkeypatch):
    calls, release = [], Event()

    # 只由测试主动放行，防止偶发网络依赖。
    def fetch(code, deadline):
        calls.append(code)
        assert release.wait(3)
        return _history(datetime.now(metrics.SHANGHAI).date(), code=code)

    monkeypatch.setattr(metrics, "_fetch_history", fetch)
    monkeypatch.setattr(metrics, "_BATCH_SECONDS", 0.15)
    codes = [CODE, "007467", "007170"]
    try:
        batch = metrics.get_research_metrics(codes)
        assert all(item["status"] == "timeout" for item in batch.values())
        assert metrics.get_research_metrics([CODE])[CODE]["status"] == "timeout"
    finally:
        release.set()
        for _, task in metrics._CACHE.values():
            task.result(timeout=2)
    assert sorted(calls) == codes[:2]
    assert metrics.get_research_metrics([CODE])[CODE]["status"] == "ok"
