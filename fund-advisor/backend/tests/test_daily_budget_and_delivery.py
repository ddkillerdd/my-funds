"""用虚构付款和只读查询替身验证跨报告限额、交叉验证和邮件预览。"""
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.encoders import jsonable_encoder

from backend.models.trade_execution import TradeExecution
from backend.schemas.purchase_confirmation import PurchaseConfirmation
from backend.services import decision_delivery_service, execution_policy
from backend.services.decision_delivery_service import build_delivery_preview
from backend.tests.test_purchase_confirmation import NOW, ReadOnlyDB, client_for, confirmation, report_data


# 使用同一份虚构下单页，为报告生成与两种预览提供有效的渠道证据。
def _quote():
    return jsonable_encoder(PurchaseConfirmation(**confirmation()).as_quote())


# 模拟本日其他报告的付款，忽略卖出和未操作，保留实际报告编号。
def _execution(code, amount=8):
    return SimpleNamespace(
        report_id=6, report_date=NOW.date().isoformat(), fund_code=code, actual_amount=amount,
    )


# 模拟对同一基金重新生成的报告，只取本轮候选金额。
def _candidate():
    data = report_data()
    data["actions"] = [{"fund_code": "013308", "action": "buy", "action_amount": 20}]
    return data


# 验证跨报告、跨渠道合计后仍然只允许当天已买基金使用剩余额度。
@pytest.mark.parametrize("payments,expected", [
    ([_execution("022430")], 0),
    ([_execution("013308"), _execution("022430", 1)], 0),
    ([_execution("")], 0),
    ([_execution("013308")], 12),
    ([_execution("013308"), _execution("013308", 2)], 10),
    ([_execution("013308"), _execution("022430", -5), _execution("270042", 0)], 12),
])
def test_daily_buy_code_spans_reports(payments, expected):
    result = execution_policy.apply_execution_policy(
        _candidate(), payments, now=NOW, channel_quotes=[_quote()],
    )
    action = result["actions"][0]
    assert action["action_amount"] == expected
    if expected == 0:
        assert action["policy_reasons"] == ["single_fund_daily_limit"]
        assert "purchase_check" not in action
    else:
        assert action["purchase_check"]["gross_payment_rmb"] == expected


# 通过两条真实路由重查跨报告的付款记录，确认账户资格不能解除单只限制。
def test_both_previews_block_a_second_fund(monkeypatch):
    class AlreadyPaidDB(ReadOnlyDB):
        # 只替换实际操作查询结果，沿用原只读报告和有效持仓查询。
        def query(self, model):
            query = super().query(model)
            if model is TradeExecution:
                query.all = lambda: [_execution("022430")]
            return query

    monkeypatch.setattr(execution_policy, "load_channel_quotes", lambda db: [_quote()])
    data = execution_policy.apply_execution_policy(_candidate(), now=NOW, channel_quotes=[_quote()])
    with client_for(AlreadyPaidDB(data), monkeypatch) as client:
        mail = client.get("/api/advisor/report/7/mail-preview").json()
        manual = client.post("/api/advisor/report/7/purchase-preview", json=confirmation()).json()
    for result in (mail, manual):
        assert result["nonzero_action_count"] == 0
        assert "single_fund_daily_limit" in result["delivery_actions"][0]["reasons"]


# 预算与渠道重查均通过也不得复活旧拦截，邮件和结构化结果必须给出原原因。
@pytest.mark.parametrize("reason,description", [
    ("purchase_channel_unverified", "账户可买性"),
    ("monthly_buy_limit_reached", "月200元"),
    ("consecutive_trading_day_cooldown", "连续操作冷却"),
    ("single_fund_daily_limit", "单日仅允许一只"),
])
@pytest.mark.parametrize("stale_amount", [0, 20])
def test_mail_preserves_original_blocks(monkeypatch, reason, description, stale_amount):
    saved = report_data()
    saved["actions"][0].update(action_amount=stale_amount, policy_reasons=[reason])
    db = ReadOnlyDB(saved)
    before = db.row.report_json
    monkeypatch.setattr(execution_policy, "load_channel_quotes", lambda db: [_quote()])
    with client_for(db, monkeypatch) as client:
        response = client.get("/api/advisor/report/7/mail-preview")
    assert response.status_code == 200
    result = response.json()
    assert result["nonzero_action_count"] == 0
    assert result["delivery_actions"][0]["reasons"] == [reason]
    assert description in result["html"]
    assert db.row.report_json == before


# 回放新旧报告失败标记，生成、预览、补充下单页证据均应拦截买卖金额。
@pytest.mark.parametrize("verdict", [
    {"passed": True, "v3_warnings": ["交叉验证LLM调用失败"]},
    {"passed": True, "v3_warnings": "交叉验证LLM调用失败"},
    {"passed": False},
    {"passed": False, "cross_validation_status": "passed"},
    {"passed": True, "cross_validation_status": "failed"},
    {"passed": True, "cross_validation_status": "skipped"},
    {"passed": True, "cross_validation_status": None},
])
def test_failed_validation_blocks_policy_and_both_previews(monkeypatch, verdict):
    data = _candidate()
    data["actions"].append({"fund_code": "022430", "action": "reduce", "action_amount": -10})
    prior = execution_policy.apply_execution_policy(data, now=NOW, channel_quotes=[_quote()])
    prior["debate_verdict"] = verdict
    before = deepcopy(prior)
    checked = execution_policy.apply_execution_policy(prior, now=NOW, channel_quotes=[_quote()])
    assert not checked["execution_policy"]["data_quality_ready"]
    for action in checked["actions"]:
        assert action["action_amount"] == 0
        assert "cross_validation_failed" in action["policy_reasons"]
        assert "purchase_check" not in action
    direct = build_delivery_preview(
        prior, 7, datetime(2026, 10, 15, 6, 10), now=NOW, budget_rechecked=True,
    )
    assert prior == before
    monkeypatch.setattr(execution_policy, "load_channel_quotes", lambda db: [_quote()])
    with client_for(ReadOnlyDB(prior), monkeypatch) as client:
        mail = client.get("/api/advisor/report/7/mail-preview").json()
    blocked = report_data()
    blocked["debate_verdict"] = verdict
    with client_for(ReadOnlyDB(blocked), monkeypatch) as client:
        manual = client.post("/api/advisor/report/7/purchase-preview", json=confirmation()).json()
    for result in (direct, mail, manual):
        assert result["nonzero_action_count"] == 0
        assert "交叉验证未通过" in result["html"]
        assert "cross_validation_failed" in result["delivery_actions"][0]["reasons"]


# 正常的新旧报告均可保留审核后的金额，且预览不放大已被裁剪的金额。
@pytest.mark.parametrize("verdict", [{"passed": True}, {"passed": True, "cross_validation_status": "passed"}])
def test_successful_check_cannot_inflate_saved_amount(monkeypatch, verdict):
    data = _candidate()
    data["debate_verdict"] = verdict
    data["actions"][0].update(action_amount=3, raw_action_amount=20, policy_status="capped")
    monkeypatch.setattr(execution_policy, "load_channel_quotes", lambda db: [_quote()])
    with client_for(ReadOnlyDB(data), monkeypatch) as client:
        result = client.get("/api/advisor/report/7/mail-preview").json()
    assert result["delivery_actions"][0]["payment_rmb"] == 3


# 只使用已有动作排除重复代码，研究列表不能改变原动作或金额。
def test_watchlist_excludes_existing_codes_and_is_separate():
    data = _candidate()
    data["actions"].append({"fund_code": "018044", "action": "hold", "action_amount": 0})
    saved = execution_policy.apply_execution_policy(data, now=NOW, channel_quotes=[_quote()])
    result = build_delivery_preview(
        saved, 7, datetime(2026, 10, 15, 6, 10), now=NOW, budget_rechecked=True,
    )
    watchlist = result["html"].split("扩展观察（仅研究，不计入持仓和付款）")[1]
    assert "013308" not in watchlist and "018044" not in watchlist
    assert "016453" in watchlist and "标的重叠" in watchlist
    assert [item["fund_code"] for item in result["delivery_actions"]] == ["013308", "018044"]
    assert [item["payment_rmb"] for item in result["delivery_actions"]] == [20, 0]
    assert result["nonzero_action_count"] == 1


# 即使研究说明包含特殊字符或无效金额，也只渲染转义文本，绝不新增付款。
def test_watchlist_escapes_dynamic_text_and_ignores_amount(monkeypatch):
    entry = {
        "fund_code": "<code>", "fund_name": "<img>", "group": "<group>",
        "note": "<script>", "overlap": False, "payment_rmb": 20,
    }
    monkeypatch.setattr(decision_delivery_service, "research_watchlist", lambda codes: [entry])
    result = build_delivery_preview(
        report_data(), 7, datetime(2026, 10, 15, 6, 10), now=NOW, budget_rechecked=True,
    )
    assert result["nonzero_action_count"] == 0
    assert len(result["delivery_actions"]) == 1
    for tag in ("code", "img", "group", "script"):
        assert f"<{tag}>" not in result["html"]
        assert f"&lt;{tag}&gt;" in result["html"]
