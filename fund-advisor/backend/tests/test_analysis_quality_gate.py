"""以虚构净值和内存模型响应验证 v3 报告质量，不访问数据库或网络。"""

import json
import math
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from backend.services.advisor_service import AdvisorService
from engine import analyzer
from engine.decision import compute_direction
from engine.llm_client import LLMConfig
from engine.models import FundHolding, NavPoint, PortfolioInput
from engine.quant import compute_all


# 生成有涨跌的净值序列，允许指定短历史、平坦净值和货币基金。
def _holding(code="SYN001", days=125, *, flat=False, money=False):
    return FundHolding(
        fund_code=code,
        fund_name="合成基金",
        current_mv=100.0,
        cost=100.0,
        is_money_fund=money,
        nav_history=[
            NavPoint(
                date=(date(2025, 1, 1) + timedelta(days=i)).isoformat(),
                nav=1.0 if flat else 1 + i / 10000 + math.sin(i) / 100,
            )
            for i in range(days)
        ],
    )


# 仅替换网络传输及盘中行情，保留量化、模型路由、报告构建和转换的实际代码。
def _run(monkeypatch, audits, holdings=None, *, invalid_step=None):
    calls = []

    # 记录各次交叉验证，其他步骤默认返回合规的虚构诊断。
    def reply(self, prompt, **kwargs):
        self._call_count += 1
        step = kwargs["step_label"]
        if step == "cross_val":
            calls.append(kwargs["model"])
            response = audits[len(calls) - 1]
            if isinstance(response, Exception):
                raise response
            return json.dumps(response)
        data = {
            "diagnosis": [{"claim": "合成判断", "confidence": 0.7}],
            "confidence": 0.8, "consensus_level": 0.8, "health_score": 70,
            "action": {"type": "hold"}, "strengths": [], "risks": [], "contradictions": [],
        }
        if invalid_step and step.startswith(invalid_step):
            data["confidence"] = True
        return json.dumps(data)

    monkeypatch.setattr(analyzer.LLMClient, "call", reply)
    config = LLMConfig(
        api_base="http://127.0.0.1:1/v1", api_key="disabled",
        primary_model="primary", fallback_models=["backup"],
    )
    engine = analyzer.Analyzer(config)
    report = engine.analyze(PortfolioInput(holdings=holdings or [_holding()]))
    service = AdvisorService.__new__(AdvisorService)
    service._build_intraday_view = lambda _: {}
    result = service._report_to_api_json(report, time.time())
    return report, result, calls


# 构造与交叉验证提示词一致的明确判断。
def _audit(score=0.8, accepted=True):
    return {"adjusted_overall_confidence": score, "overall_audit_pass": accepted}


# 无有效结论时，不能凭默认值或合法 JSON 外壳获得通过状态。
@pytest.mark.parametrize("response", [
    TimeoutError("SYNTHETIC_PRIVATE_ERROR"), {}, {"overall_audit_pass": True},
    {"adjusted_overall_confidence": 0.7}, _audit(accepted="false"),
    _audit(None), _audit(True), _audit("0.9"), _audit(-0.01), _audit(1.01),
    _audit(float("nan")), _audit(float("inf")),
])
def test_unusable_audit_fails_closed(monkeypatch, caplog, response):
    _, result, calls = _run(monkeypatch, [response, response])
    verdict = result["debate_verdict"]
    assert calls == ["primary", "backup"]
    assert verdict["cross_validation_status"] == "failed"
    assert verdict["passed"] is False and verdict["v3_overall_confidence"] == 0
    assert result["degradation"]["any"] and "cross_val" in result["degradation"]["steps"]
    assert "SYNTHETIC_PRIVATE_ERROR" not in caplog.text
    json.dumps(result, allow_nan=False)


# 有效的否决结论必须保留，不能换模型直到取得肯定答案。
@pytest.mark.parametrize("response", [_audit(1, False), _audit(0.4), _audit(0)])
def test_rejection_is_final(monkeypatch, response):
    _, result, calls = _run(monkeypatch, [response])
    assert calls == ["primary"]
    assert result["debate_verdict"]["cross_validation_status"] == "rejected"
    assert result["debate_verdict"]["passed"] is False
    assert result["degradation"]["any"]


# 首选响应不合规但备用成功时，仅采纳真实合格的分数。
def test_valid_backup_recovers(monkeypatch):
    report, result, calls = _run(monkeypatch, [_audit(True), _audit(1)])
    assert calls == ["primary", "backup"]
    assert result["debate_verdict"]["cross_validation_status"] == "passed"
    assert result["debate_verdict"]["passed"] is True
    assert result["debate_verdict"]["v3_overall_confidence"] == 1
    assert not result["degradation"]["any"]
    assert result["completeness"]["pct"] == 100
    assert report.completeness.total_indicators_expected > 0


# 交叉验证跳过时不得显示审核通过，也不能把短历史算作指标齐全。
def test_short_history_marks_skipped(monkeypatch):
    _, result, calls = _run(monkeypatch, [], [_holding(days=5)])
    assert calls == []
    assert result["debate_verdict"]["cross_validation_status"] == "skipped"
    assert result["debate_verdict"]["passed"] is False
    assert result["degradation"]["any"]
    assert 0 <= result["completeness"]["pct"] < 100


# 只移除第二只基金本应有的收益指标，缺项必须落到对应基金且不改动质量评级。
def test_missing_required_indicator_is_counted_per_fund(monkeypatch):
    original = analyzer.build_ground_truth

    # 模拟计算链中一项有效期内的指标缺失。
    def missing_return(holdings):
        ground = original(holdings)
        ground["per_fund"][1].returns.annual_return_pct = None
        return ground

    monkeypatch.setattr(analyzer, "build_ground_truth", missing_return)
    report, result, _ = _run(monkeypatch, [_audit()], [_holding(), _holding("SYN002")])
    completeness = report.completeness
    assert completeness.total_indicators_computed == completeness.total_indicators_expected - 1
    assert 0 < result["completeness"]["pct"] < 100
    assert result["completeness"]["data_quality"] == "adequate"
    assert [item["degraded"] for item in result["per_fund_diagnosis"]] == [False, True]
    assert "quant_SYN002" in result["degradation"]["steps"]


# 指标缺少适用窗口、零波动无法计算夏普、货币基金无技术面均不计故障。
@pytest.mark.parametrize("holding", [_holding(days=20), _holding(flat=True)])
def test_optional_or_undefined_metrics_are_excluded(monkeypatch, holding):
    _, result, _ = _run(monkeypatch, [_audit()], [holding, _holding("CASH", days=0, money=True)])
    assert result["completeness"]["pct"] == 100
    assert not result["degradation"]["any"]


# 视角和辩论不能把布尔值当作有效的置信度写入报告。
@pytest.mark.parametrize("step", ["trend", "risk", "value", "tech", "debate"])
def test_invalid_step_score_is_degraded(monkeypatch, step):
    _, result, _ = _run(monkeypatch, [_audit()], invalid_step=step)
    assert result["per_fund_diagnosis"][0]["degraded"]
    assert result["degradation"]["any"]


# 遇到事实卡拼装失败也要返回明确的验证失败，不能丢弃已得到的量化报告。
def test_cross_validation_preparation_fails_closed(monkeypatch):
    # 只模拟交叉验证阶段的本地准备故障。
    def fail_card(_):
        raise ValueError("SYNTHETIC_PREPARATION_ERROR")

    monkeypatch.setattr(analyzer, "build_fact_card", fail_card)
    _, result, calls = _run(monkeypatch, [])
    assert calls == []
    assert result["debate_verdict"]["cross_validation_status"] == "failed"
    assert result["debate_verdict"]["passed"] is False
    assert result["degradation"]["any"]


# 252 个收益区间需要首尾在内共 253 条净值，验证实际查询窗口及方向分数输入。
@pytest.mark.parametrize("available", [252, 253, 300])
def test_year_momentum_uses_latest_253_nav_points(available):
    source = _holding(days=available)
    rows = [
        SimpleNamespace(nav_date=point.date, unit_nav=point.nav)
        for point in reversed(source.nav_history)
    ]

    # 捕获 SQL 取数上限，按真实数据库的倒序返回合成记录。
    def execute(statement):
        sql = str(statement.compile(compile_kwargs={"literal_binds": True})).upper()
        assert "ORDER BY FUND_NAV_HISTORY.NAV_DATE DESC" in sql and "LIMIT 253" in sql
        return SimpleNamespace(all=lambda: rows[:253])

    service = AdvisorService.__new__(AdvisorService)
    service.db = SimpleNamespace(execute=execute)
    history = service._load_nav_history(source.fund_code)
    assert history == source.nav_history[-253:]
    source.nav_history = history
    qi = compute_all(source)
    checks = analyzer._required_indicators(qi)
    if available < 253:
        assert qi.returns.return_1y_pct is None and "return_1y" not in checks
        return
    expected = round((history[-1].nav / history[0].nav - 1) * 100, 2)
    assert qi.returns.return_1y_pct == pytest.approx(expected)
    assert checks["return_1y"]
    direction = compute_direction(qi, "sideways")
    qi.returns.return_1y_pct = None
    assert not analyzer._required_indicators(qi)["return_1y"]
    assert direction - compute_direction(qi, "sideways") == pytest.approx(0.5 * expected / 25)
