"""合成交叉验证和辩论可靠性测试，不访问外部服务。"""
import json

import pytest

from engine import analyzer
from engine.analyzer import Analyzer
from engine.llm_client import LLMAuthenticationError, LLMConfig
from engine.models import (
    AnalysisReport, DebateSummary, DiagnosisItem, FundDiagnosis, PortfolioDiagnosis,
    RiskViewDiagnosis, TechnicalViewDiagnosis, TrendViewDiagnosis, ValueViewDiagnosis,
)
from engine.quant import compute_all
from engine.prompts import build_cross_validation_prompt
from .fixtures import make_holding


# 构造只含虚构数据的分析器。
def _engine():
    return Analyzer(LLMConfig(api_base='http://127.0.0.1:1/v1', api_key='synthetic',
                              primary_model='primary', fallback_models=['backup']))


# 创建通过结构校验的最小辩论对象。
def _debate_json(**overrides):
    result = {
        'contradictions': [], 'consensus_level': 0.7, 'health_score': 65,
        'strengths': ['合成优势'], 'risks': ['合成风险'], 'action': {'type': 'sell', 'change_pct': -99},
        'confidence': 0.7,
    }
    result.update(overrides)
    return json.dumps(result, ensure_ascii=False)


# 创建字段对应齐全的单基金审核报告。
def _audit_report():
    qi = compute_all(make_holding('SYN-AUDIT', '审核合成基金', days=40))
    return AnalysisReport(per_fund_diagnosis=[FundDiagnosis(
        fund_code=qi.fund_code, fund_name=qi.fund_name, ground_truth=qi,
    )]), [qi]


# 摘要按基金代码关联事实卡，必须保留末只基金且无整体截断。
def test_cross_validation_summary_keeps_last_fund_and_key_fields(monkeypatch):
    engine = _engine()
    captured = {}
    holdings = [make_holding(f'SYN{i:03}', f'合成{i}', days=40) for i in range(5)]
    diagnoses = []
    for holding in holdings:
        qi = compute_all(holding)
        diagnoses.append(FundDiagnosis(
            fund_code=holding.fund_code, fund_name=holding.fund_name, ground_truth=qi,
            trend_view=TrendViewDiagnosis(overall_score=71, confidence=0.8,
                                          diagnosis=[DiagnosisItem(claim='首只长判断' * 150, evidence='虚构指标')]),
            risk_view=RiskViewDiagnosis(overall_score=42, confidence=0.6,
                                        key_risk='末只独有风险标识' if holding.fund_code == 'SYN004' else '合成风险'),
            value_view=ValueViewDiagnosis(overall_score=55, confidence=0.5),
            technical_view=TechnicalViewDiagnosis(overall_score=60, confidence=0.7),
            debate_summary=DebateSummary(health_score=58, confidence=0.6,
                                         risks=['主要风险'], action={'action': 'hold', 'target_amount': 1234,
                                                                      'risk_hits': ['R1']}),
            degraded=(holding.fund_code == 'SYN004'), degraded_steps=['合成降级'] if holding.fund_code == 'SYN004' else [],
        ))
    report = AnalysisReport(per_fund_diagnosis=diagnoses,
                            portfolio_diagnosis=PortfolioDiagnosis(overall_health_score=61,
                                                                   concentration_risk={'level': 'moderate'},
                                                                   correlation_issues=[{'pair': ['SYN000', 'SYN004']}]))

    # 用脱敏虚构摘要确认完整输入，并返回有效审核结论。
    def fake_call(prompt, **kwargs):
        captured['prompt'] = prompt
        return json.dumps({'overall_audit_pass': True, 'adjusted_overall_confidence': 0.8, 'warnings': []})

    monkeypatch.setattr(engine.llm, 'call', fake_call)
    result = engine._cross_validate(report, [fd.ground_truth for fd in diagnoses], [])
    prompt = captured['prompt']
    assert result.cross_validation_status == 'passed'
    assert 'SYN004' in prompt and 'R1' in prompt and 'risk_hits' in prompt
    assert 'SYN000' in prompt and 'SYN003' in prompt
    assert '末只独有风险标识' in prompt
    assert '... (truncated)' not in prompt


# 辩论主响应结构不合规时应切换备用，且保留量化动作。
def test_debate_invalid_primary_uses_backup_and_keeps_quant_action(monkeypatch):
    engine = _engine()
    qi = compute_all(make_holding('SYN001', '合成', days=60))
    calls = []
    protected_action = {'action': 'hold', 'type': 'hold', 'action_amount': 0.0,
                        'target_amount': 12345.0, 'target_weight': 0.25, 'risk_hits': ['R2']}
    monkeypatch.setattr(analyzer, 'build_position_action', lambda *args, **kwargs: dict(protected_action))

    def fake_call(prompt, **kwargs):
        calls.append(kwargs['model'])
        return _debate_json(confidence=True) if len(calls) == 1 else _debate_json()

    monkeypatch.setattr(engine.llm, 'call', fake_call)
    summary = engine._debate_synthesis(
        qi, TrendViewDiagnosis(overall_score=60, confidence=0.7),
        RiskViewDiagnosis(overall_score=50, confidence=0.7),
        ValueViewDiagnosis(overall_score=60, confidence=0.7),
        TechnicalViewDiagnosis(overall_score=60, confidence=0.7),
    )
    assert calls == ['primary', 'backup']
    assert summary.action['action'] == protected_action['action']
    assert summary.action['action_amount'] == protected_action['action_amount']
    assert summary.action['target_amount'] == protected_action['target_amount']
    assert summary.action['risk_hits'] == protected_action['risk_hits']


# 认证失败停止模型切换并输出脱敏降级结果。
def test_debate_auth_failure_does_not_call_backup(monkeypatch, caplog):
    engine = _engine()
    qi = compute_all(make_holding('SYN001', '合成', days=60))
    calls = []

    def fake_call(prompt, **kwargs):
        calls.append(kwargs['model'])
        raise LLMAuthenticationError(401)

    monkeypatch.setattr(engine.llm, 'call', fake_call)
    summary = engine._debate_synthesis(
        qi, TrendViewDiagnosis(), RiskViewDiagnosis(), ValueViewDiagnosis(), TechnicalViewDiagnosis(),
    )
    assert calls == ['primary']
    assert summary.uncertainties
    assert '401' not in caplog.text


# 有效的明确否决必须直接返回，不因低分而请求备用。
def test_cross_validation_rejection_is_final(monkeypatch):
    engine = _engine()
    calls = []

    def fake_call(prompt, **kwargs):
        calls.append(kwargs['model'])
        return json.dumps({'overall_audit_pass': False, 'adjusted_overall_confidence': 0.3, 'warnings': ['合成问题']})

    monkeypatch.setattr(engine.llm, 'call', fake_call)
    report, qis = _audit_report()
    result = engine._cross_validate(report, qis, [])
    assert calls == ['primary']
    assert result.cross_validation_status == 'rejected'


# 明确否决即使缺少分数或包含旧版附加字段，也不能被备用覆盖。
@pytest.mark.parametrize('response', [
    {'overall_audit_pass': False, 'warnings': ['明确否决']},
    {'overall_audit_pass': False, 'adjusted_overall_confidence': 0.2, 'issues': ['旧版附加字段']},
])
def test_explicit_rejection_with_legacy_fields_is_final(monkeypatch, response):
    engine = _engine()
    calls = []
    monkeypatch.setattr(engine.llm, 'call', lambda prompt, **kwargs: calls.append(kwargs['model']) or json.dumps(response))
    report, qis = _audit_report()
    result = engine._cross_validate(report, qis, [])
    assert calls == ['primary']
    assert result.cross_validation_status == 'rejected'
    if response.get('adjusted_overall_confidence') is None:
        assert result.overall == 0


# 备用警告规则只格式化模板，不改写用户输入中相同的字面文本。
def test_backup_warning_template_does_not_replace_input_text():
    literal = 'warnings 只列简短问题，可为空数组。'
    prompt = build_cross_validation_prompt(literal, '合成事实', compact=True)
    assert literal in prompt
    assert 'warnings 可为空；如有，最多 1 条简短警告。' in prompt
    assert '只包含以下三个字段' in prompt


# 重复字段和额外文本不是完整对象，主备都无效时返回失败降级。
def test_cross_validation_duplicate_keys_and_both_fail(monkeypatch):
    engine = _engine()
    calls = []
    invalid = '{"overall_audit_pass":true,"overall_audit_pass":false,"adjusted_overall_confidence":0.9}'
    monkeypatch.setattr(engine.llm, 'call', lambda prompt, **kwargs: calls.append(kwargs['model']) or invalid)
    report, qis = _audit_report()
    result = engine._cross_validate(report, qis, [])
    assert calls == ['primary', 'backup']
    assert result.cross_validation_status == 'failed'


# 交叉验证认证失败时不请求备用模型。
def test_cross_validation_auth_stops_fallback(monkeypatch):
    engine = _engine()
    calls = []

    def fake_call(prompt, **kwargs):
        calls.append(kwargs['model'])
        raise LLMAuthenticationError(403)

    monkeypatch.setattr(engine.llm, 'call', fake_call)
    report, qis = _audit_report()
    result = engine._cross_validate(report, qis, [])
    assert calls == ['primary']
    assert result.cross_validation_status == 'failed'

