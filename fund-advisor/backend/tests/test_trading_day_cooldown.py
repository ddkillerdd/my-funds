"""用虚构报告、渠道证据和内存数据库验证上海交易日冷却及历史窗口。"""

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.models.trade_execution import TradeExecution
from backend.services.execution_policy import apply_execution_policy_from_db
from backend.tests.test_purchase_channel_policy import quote, report


# 在独立内存库执行生产查询，避免查询替身忽略实际日期过滤条件。
def _decision(today, payments, *, oversold=False, annual_return=8):
    candidate = report()
    candidate["per_fund_diagnosis"] = [{
        "fund_code": "000001",
        "quant": {"data_quality": "good", "annual_return": annual_return},
    }]
    if oversold:
        candidate["intraday_view"] = {
            "000001": {"decision_live": True, "realtime_ok": True, "signal": "oversold"},
        }
    engine = create_engine("sqlite:///:memory:")
    TradeExecution.__table__.create(engine)
    with Session(engine) as db:
        for index, (day, amount) in enumerate(payments, start=1):
            db.add(TradeExecution(
                id=index, report_id=index, report_date=day, fund_code="000001", actual_amount=amount,
                created_at=datetime.fromisoformat(f"{day}T06:10:00"),
            ))
        db.flush()
        return apply_execution_policy_from_db(
            db, candidate, now=datetime.fromisoformat(f"{today}T14:00:00+08:00"),
            confirmed_quotes=[quote(observed_at=f"{today}T13:55:00+08:00")],
        )


# 首个交易日即使跨月、跨年或经历周末调休也要冷却，次个交易日恢复正常。
@pytest.mark.parametrize("bought,first,second", [
    ("2025-01-27", "2025-02-05", "2025-02-06"),
    ("2025-12-31", "2026-01-05", "2026-01-06"),
    ("2026-02-13", "2026-02-24", "2026-02-25"),
    ("2026-04-30", "2026-05-06", "2026-05-07"),
    ("2026-09-18", "2026-09-21", "2026-09-22"),
    ("2026-09-30", "2026-10-08", "2026-10-09"),
    ("2026-12-31", "2027-01-04", "2027-01-05"),
    ("2027-02-04", "2027-02-15", "2027-02-16"),
    ("2027-06-08", "2027-06-10", "2027-06-11"),
])
def test_cooldown_spans_closed_dates(bought, first, second):
    history = [(bought, 10)]
    first_result = _decision(first, history)
    policy = first_result["execution_policy"]
    assert policy["previous_trading_day"] == policy["last_buy_date"] == bought
    assert policy["cooldown_active"] is True
    assert policy["monthly_buy_spent_rmb"] == (10 if first[:7] == bought[:7] else 0)
    assert first_result["actions"][0]["action_amount"] == 0
    assert first_result["actions"][0]["policy_reasons"] == ["consecutive_trading_day_cooldown"]

    second_result = _decision(second, history)
    assert second_result["execution_policy"]["cooldown_active"] is False
    assert second_result["actions"][0]["action_amount"] == 20


# 休市期间的错误日期反馈不得提前解除冷却，未操作、卖出和未来记录不算买入。
def test_feedback_between_sessions_cannot_clear_cooldown():
    result = _decision("2026-10-08", [
        ("2026-09-30", 8), ("2026-10-02", 7), ("2026-10-06", -3),
        ("2026-10-07", 0), ("2026-10-09", 100),
    ])
    policy = result["execution_policy"]
    assert policy["last_buy_date"] == "2026-10-02"
    assert policy["monthly_buy_spent_rmb"] == 7
    assert result["actions"][0]["policy_reasons"] == ["consecutive_trading_day_cooldown"]


# 超跌和正收益只豁免相邻日冷却，日限额维持原约束。
@pytest.mark.parametrize("annual_return,today_spent,expected", [(0, 0, 0), (8, 5, 15), (8, 20, 0)])
def test_strict_exception_keeps_budget_limits(annual_return, today_spent, expected):
    result = _decision(
        "2026-10-08", [("2026-09-30", 20), ("2026-10-08", today_spent)],
        oversold=True, annual_return=annual_return,
    )
    action = result["actions"][0]
    assert action["cooldown_exception"] is (annual_return > 0)
    assert action["action_amount"] == expected


# 春节前用尽当月额度后，节后首日即使符合严格例外也不能再付款。
def test_cooldown_exception_keeps_monthly_limit():
    dates = ["02", "03", "04", "05", "06", "09", "10", "11", "12", "13"]
    history = [(f"2026-02-{day}", 20) for day in dates]
    result = _decision("2026-02-24", history, oversold=True)
    action = result["actions"][0]
    assert action["cooldown_exception"] is True
    assert action["policy_reasons"] == ["monthly_buy_limit_reached"]
    assert action["action_amount"] == 0


# 当日同只基金的付款只影响剩余额度，不能独自触发连续日限制。
def test_same_day_payment_alone_does_not_trigger_cooldown():
    result = _decision("2026-10-08", [("2026-09-29", 12), ("2026-10-08", 7)])
    assert result["execution_policy"]["cooldown_active"] is False
    assert result["actions"][0]["action_amount"] == 13


# 休市及未知日历不能被超跌信号绕过，包括覆盖起始年无法确认前一交易日的情形。
@pytest.mark.parametrize("bought,today,reason", [
    ("2026-09-30", "2026-10-06", "non_trading_day"),
    ("2026-10-09", "2026-10-10", "non_trading_day"),
    ("2024-12-31", "2025-01-02", "trading_calendar_unavailable"),
    ("2027-12-31", "2028-01-05", "trading_calendar_unavailable"),
])
def test_closed_or_unknown_calendar_blocks_exception(bought, today, reason):
    result = _decision(today, [(bought, 10)], oversold=True)
    action = result["actions"][0]
    assert result["execution_policy"]["last_buy_date"] == bought
    assert action["action_amount"] == 0
    assert action["cooldown_exception"] is False
    assert action["policy_reasons"] == [reason]
