"""用内存报告和虚构下单页验证现金上限与报告身份。"""
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.api import advisor
from backend.models.advisor_report import AdvisorReport
from backend.services import config_service
from backend.services.execution_policy import apply_execution_policy
from backend.tests.test_daily_budget_and_delivery import NOW, _candidate, _execution, _quote
from backend.tests.test_purchase_confirmation import ReadOnlyDB, client_for, confirmation, report_data


# 可用资金与日月上限同时收紧，确认过的历史付款跨渠道扣除一次。
@pytest.mark.parametrize("cash,paid,expected", [(10, 7.01, 2.99), (10, 10, 0), (200, 7, 13)])
def test_cash_after_actual_payments(cash, paid, expected):
    report = _candidate()
    report["incremental_allocation"] = {"available_capital": cash}
    result = apply_execution_policy(report, [_execution("013308", paid), _execution("013308", -100)],
                                    now=NOW, channel_quotes=[_quote()], daily_limit=100, monthly_limit=800)
    policy = result["execution_policy"]
    assert policy["daily_buy_limit_rmb"] == 20 and policy["monthly_buy_limit_rmb"] == 200
    assert result["actions"][0]["action_amount"] == policy["cash_remaining_rmb"] == expected


# 确认是只读操作，以生成报告和确认时较小的现金为准。
@pytest.mark.parametrize("snapshot,live,expected", [
    (20, 0, 0), (20, None, 0), (0, 20, 0), (None, 20, 0), (False, 20, 0),
    ("NaN", 20, 0), (-1, 20, 0), (8.339, 20, 8.33), (20, 8.339, 8.33), (200, 200, 20),
])
def test_confirm_never_exceeds_available_cash(monkeypatch, snapshot, live, expected):
    saved = report_data()
    saved["incremental_allocation"] = {"available_capital": snapshot}
    db = ReadOnlyDB(saved)
    before = db.row.report_json
    monkeypatch.setattr(config_service, "get_available_capital", lambda db: live)
    with client_for(db, monkeypatch) as client:
        response = client.post("/api/advisor/report/7/purchase-preview", json=confirmation())
    assert response.status_code == 200
    data = response.json()
    assert data["delivery_actions"][0]["payment_rmb"] == expected
    if expected == 0:
        assert "cash_unavailable" in data["delivery_actions"][0]["reasons"]
    assert data["confirmation_saved"] is data["email_sent"] is data["auto_order"] is False
    assert before == db.row.report_json


# 搜索到的可买渠道不应越过上游风控锁。
@pytest.mark.parametrize("markers", [{"friction_held": True}, {"risk_hits": ["hard_drawdown_stop"]}])
def test_confirmation_cannot_override_risk(monkeypatch, markers):
    saved = report_data()
    saved["actions"][0].update(markers)
    with client_for(ReadOnlyDB(saved), monkeypatch) as client:
        result = client.post("/api/advisor/report/7/purchase-preview", json=confirmation()).json()
    assert result["nonzero_action_count"] == 0
    assert "hard_risk_limit" in result["delivery_actions"][0]["reasons"]


# 正好到期时后端也不能返回正金额，与前端计时一致。
def test_preview_rejects_exact_report_expiry(monkeypatch):
    db = ReadOnlyDB()
    db.row.created_at = datetime(2026, 10, 15, 5, 50)
    with client_for(db, monkeypatch) as client:
        result = client.post("/api/advisor/report/7/purchase-preview", json=confirmation()).json()
    assert result["nonzero_action_count"] == 0
    assert "stale_report" in result["delivery_actions"][0]["reasons"]


# 无效的新配置不能回落到历史较高额度。
@pytest.mark.parametrize("invalid", ["", "NaN", "Infinity", "非法", "-1", True])
def test_invalid_new_capital_does_not_reuse_legacy(monkeypatch, invalid):
    monkeypatch.setattr(config_service, "get_config", lambda db, key: invalid)
    monkeypatch.setattr(config_service, "get_total_capital", lambda db: 1000)
    assert config_service.get_available_capital(None) == 0


# 两份报告同秒生成时，首屏使用较新主键，历史页保留所选主键。
def test_read_routes_expose_database_identity_not_body_id():
    engine = create_engine("sqlite:///:memory:")
    AdvisorReport.__table__.create(engine)
    with Session(engine) as db:
        for key in (7, 8):
            db.add(AdvisorReport(id=key, report_json='{"report_id":1}', model_used="synthetic",
                                 created_at=datetime(2026, 10, 15, 6, 10)))
        db.flush()
        assert advisor.get_latest_report(db)["report_id"] == 8
        assert advisor.get_report_by_id(7, db)["report_id"] == 7
    engine.dispose()
