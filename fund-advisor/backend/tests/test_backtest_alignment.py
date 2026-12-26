"""回测端点和旧统计隔离的合成回归测试，仅使用内存数据库与模拟行情。"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.models.advice_snapshot import AdviceSnapshot
from backend.models.factor_hit_rate import FactorHitRate
from backend.models.nav_history import FundNavHistory
from backend.services import backtest_service as service
from engine import market_data


START = date(2026, 6, 1)
TARGET = START + timedelta(days=20)  # 周日
MONDAY = TARGET + timedelta(days=1)
TUESDAY = TARGET + timedelta(days=2)
LATE = TARGET + timedelta(days=8)


# 每个测试单独建表，禁止在数据库测试中调用任何真实基准接口。
@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    for model in (AdviceSnapshot, FactorHitRate, FundNavHistory):
        model.__table__.create(engine)
    monkeypatch.setattr(service, "_last_completed_day", lambda: LATE)
    monkeypatch.setattr(service.BacktestService, "_fetch_benchmark_series", lambda self: pytest.fail("禁止外部取数"))
    with Session(engine) as session:
        yield session
    engine.dispose()


# 建立虚构建议，特意保留不等于正式建议日净值的旧估计值。
def _snapshot(pk=1, day=START, **fields):
    return AdviceSnapshot(
        id=pk, fund_code="000001", advice_date=day, action="increase",
        nav_at_advice=Decimal("0.9999"), created_at=datetime.combine(day, datetime.min.time()), **fields,
    )


# 写入最小化历史净值夹具，所有记录只保存在本次内存会话中。
def _seed(db, points, *snapshots):
    db.add_all(snapshots or [_snapshot()])
    db.add_all([
        FundNavHistory(id=i, fund_code="000001", nav_date=day, unit_nav=value)
        for i, (day, value) in enumerate(points.items(), start=1)
    ])
    db.commit()


# 使用固定日期与指数点位，不调用网络。
def _with_index(db, monkeypatch, closes):
    svc = service.BacktestService(db)
    monkeypatch.setattr(svc, "_fetch_benchmark_series", lambda: {d.isoformat(): value for d, value in closes.items()})
    return svc


# 任务即使晚跑，仍用首个基金和指数均有效的日期，周末、早一天及后续涨跌均不能覆盖。
def test_aligned_endpoints_not_run_date(db, monkeypatch):
    _seed(db, {
        START: 1, TARGET - timedelta(days=2): 3, TARGET: 2, MONDAY: 1.01,
        TUESDAY: 1.3, LATE: 1.8,
    }, _snapshot(benchmark_name="旧标签"))
    svc = _with_index(db, monkeypatch, {START: 100, TARGET: 100, MONDAY: 102, TUESDAY: 99, LATE: 90})
    assert svc.validate_due() == 1
    row = db.get(AdviceSnapshot, 1)
    assert row.validation_date == MONDAY
    assert row.nav_at_advice == 1 and row.nav_at_validation == Decimal("1.01")
    assert row.benchmark_name == "沪深300"
    assert row.benchmark_at_advice == 100 and row.benchmark_at_validation == 102
    assert row.relative_return == Decimal("-0.01") and row.verdict == "miss"
    assert svc.validate_due() == 0


# 到期日恰为共同交易日时直接采用当天，不顺延到次日或任务执行日。
def test_exact_twenty_calendar_days(db, monkeypatch):
    start = START + timedelta(days=1)
    _seed(db, {start: 1, MONDAY: 1.01, TUESDAY: 0.98}, _snapshot(day=start))
    svc = _with_index(db, monkeypatch, {start: 100, MONDAY: 100, TUESDAY: 100})
    assert svc.validate_due() == 1
    row = db.get(AdviceSnapshot, 1)
    assert (row.validation_date - row.advice_date).days == 20
    assert row.verdict == "hit"


# 基金、指数单边有数据的日子不能拼接，两个端点都必须同日。
def test_first_common_day_after_cross_market_delay(db, monkeypatch):
    _seed(db, {START: 1, MONDAY: 1.3, LATE: 1.01})
    svc = _with_index(db, monkeypatch, {START: 100, TUESDAY: 100, LATE: 100})
    assert svc.validate_due() == 1
    assert db.get(AdviceSnapshot, 1).validation_date == LATE


# 无有效基准时保留待验，不能把基金自身涨幅当作相对收益或写为中性。
@pytest.mark.parametrize("closes", [
    {}, {START: 100}, {MONDAY: 102}, {START: 0, MONDAY: 100},
    {START: 100, MONDAY: float("nan")}, {START: 100, MONDAY: float("inf")},
    {START: 100, MONDAY: -100}, {START: 100, MONDAY: "不可用"},
])
def test_missing_index_keeps_pending(db, monkeypatch, closes):
    _seed(db, {START: 1, MONDAY: 1.1})
    svc = _with_index(db, monkeypatch, closes)
    assert svc.validate_due() == 0
    row = db.get(AdviceSnapshot, 1)
    assert row.status == "pending" and row.verdict is None and row.validation_date is None
    assert row.nav_at_advice == Decimal("0.9999")
    assert not db.dirty


# 无同日正式净值、不足二十天、超出有限回看范围时都不请求行情。
def test_no_matching_start_skips_fetch(db):
    old = START - timedelta(days=100)
    _seed(db, {START - timedelta(days=3): 1, MONDAY: 1.1, old: 1},
          _snapshot(), _snapshot(2, old), _snapshot(3, MONDAY))
    assert service.BacktestService(db).validate_due() == 0


# 没有有效的到期日净值时不回退前日，也不使用窗口外净值。
def test_missing_nav_and_out_of_window_values_are_not_substitutes(db, monkeypatch):
    beyond = TARGET + timedelta(days=11)
    future = beyond + timedelta(days=1)
    monkeypatch.setattr(service, "_last_completed_day", lambda: beyond)
    _seed(db, {START: 1, TARGET - timedelta(days=2): 1.4, MONDAY: 0, beyond: 1.5, future: 1.6})
    svc = _with_index(db, monkeypatch, {START: 100, MONDAY: 110, beyond: 120, future: 125})
    assert svc.validate_due() == 0
    assert db.get(AdviceSnapshot, 1).status == "pending"


# 验证当日仍在盘中时不提前读取当日行情，大批量待验时只处理有限样本。
def test_batch_limit_and_cutoff(db, monkeypatch):
    monkeypatch.setattr(service, "MAX_BATCH_SIZE", 2)
    monkeypatch.setattr(service, "_last_completed_day", lambda: TARGET)
    _seed(db, {START: 1, MONDAY: 1.1}, *[_snapshot(i) for i in range(1, 4)])
    svc = _with_index(db, monkeypatch, {START: 100, MONDAY: 100})
    assert svc.validate_due() == 0
    monkeypatch.setattr(service, "_last_completed_day", lambda: MONDAY)
    assert svc.validate_due() == 2
    assert svc.validate_due() == 1


# 使用 UTC 时钟跨越北京时间凌晨边界，排除尚在缓存有效期的前日盘中价格。
@pytest.mark.parametrize("utc_hour,expected", [(18, date(2026, 6, 21)), (19, MONDAY), (6, date(2026, 6, 21))])
def test_shanghai_close_cutoff(monkeypatch, utc_hour, expected):
    class FrozenClock(datetime):
        # 返回指定 UTC 时刻对应的目标时区时间。
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 6, 22, utc_hour, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(service, "datetime", FrozenClock)
    assert service._last_completed_day() == expected


# 已验证的缺基准记录和旧缓存不能再参与统计或后续模型反馈，数据库原记录保持不变。
def test_missing_benchmark_excluded_from_stats_feedback_and_refresh(db):
    valid = _snapshot(status="validated", verdict="miss", benchmark_at_advice=100, benchmark_at_validation=102)
    legacy = _snapshot(2, status="validated", verdict="hit", benchmark_at_advice=100,
                       benchmark_at_validation=None, benchmark_change_pct=0, relative_return=0.1)
    invalid = _snapshot(3, status="validated", verdict="hit", benchmark_at_advice=0, benchmark_at_validation=101)
    _seed(db, {}, valid, legacy, invalid, _snapshot(4, status="expired"), _snapshot(5))
    for i, (factor, kind) in enumerate([("increase", "action"), ("all", "overall"), ("reduce", "action")], 1):
        db.add(FactorHitRate(id=i, factor_key=factor, action_type=kind, total=1, hits=1, miss=0,
                             rolling_window=1, hit_rate=1, updated_at=datetime(2026, 6, 29)))
    db.commit()
    svc = service.BacktestService(db)
    stats = svc.get_stats()
    assert stats.validated == 1 and stats.excluded_missing_benchmark == 2
    assert stats.pending == 1 and stats.total_advice == 5
    assert stats.hits == 0 and stats.miss == 1 and stats.hit_rate == 0
    assert stats.by_action["increase"]["directional"] == 1
    assert len(stats.factor_rates) == 2 and all(rate.hit_rate == 0 for rate in stats.factor_rates)
    assert stats.benchmark_name == "沪深300" and "统一市场对照" in stats.benchmark_scope
    excluded = [r for r in stats.recent_advice if r.excluded_missing_benchmark]
    assert len(excluded) == 2 and all(r.verdict is None and r.relative_return is None for r in excluded)
    assert svc.get_feedback().action_hit_rates == {"increase": 0}
    assert db.get(FactorHitRate, 1).hit_rate == 1 and legacy.verdict == "hit"
    assert not db.dirty
    assert svc.refresh_hit_rates(rolling_window=1) == 2
    assert db.get(FactorHitRate, 1).hit_rate == 0 and legacy.verdict == "hit"


# 只剩缺基准样本时，即使历史缓存仍有命中也不得作为可信证据提供给模型。
def test_all_missing_leaves_no_feedback(db):
    _seed(db, {}, _snapshot(status="validated", verdict="hit", benchmark_at_validation=100))
    db.add(FactorHitRate(id=1, factor_key="increase", action_type="action", hit_rate=1,
                         total=1, hits=1, miss=0, rolling_window=10, updated_at=datetime(2026, 6, 29)))
    db.commit()
    svc = service.BacktestService(db)
    stats = svc.get_stats()
    assert stats.excluded_missing_benchmark == 1 and stats.validated == 0
    assert stats.hit_rate is None and not stats.factor_rates
    feedback = svc.get_feedback()
    assert not feedback.has_evidence and not feedback.action_hit_rates


# 直接调用引擎的行情解析逻辑，仅替换 HTTP 与磁盘缓存，核对日 K 线的日期和收盘价字段。
def test_real_index_parser_with_mock_http_only(monkeypatch):
    calls = []

    # 从内存提供虚构 K 线，断言使用原指数和日线格式，禁止任何网络连接。
    async def fake_get(client, url, *, params, headers):
        calls.append(params)
        assert params["secid"] == "1.000300" and params["klt"] == "101"
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "data": {"klines": ["2026-06-01,101,100,103,99,1000", "2026-06-22,99,102,104,96,2000"]},
        })

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(market_data, "_cache_get", lambda *args: None)
    monkeypatch.setattr(market_data, "_cache_set", lambda *args: None)
    assert service.BacktestService._fetch_benchmark_series() == {"2026-06-01": 100, "2026-06-22": 102}
    assert len(calls) == 1


# 已有事件循环时不嵌套 asyncio.run，也不提前构造或遗留网络协程。
def test_running_loop_defers_benchmark():
    # 模拟上层已有事件循环的特殊入口。
    async def nested():
        return service.BacktestService._fetch_benchmark_series()

    assert asyncio.run(nested()) == {}
