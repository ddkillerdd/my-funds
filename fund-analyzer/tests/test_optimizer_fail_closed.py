"""仅用合成净值和可控的回测结果验证自适应参数的采纳门槛。"""

import json
from dataclasses import asdict
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from engine import adaptive_optimizer as optimizer
from engine.models import NavPoint
from engine.strategy_config import RiskClass, class_default


# 构造五百日合成净值，按默认比例切为三百日训练和两百日测试。
@pytest.fixture
def funds():
    first = date(2024, 1, 1)
    navs = [
        NavPoint(date=(first + timedelta(days=i)).isoformat(), nav=1.0 + i * 0.001)
        for i in range(500)
    ]
    return [{"code": "SYNTH", "name": "合成基金", "nav_history": navs}]


# 生成一次回测结果，超额收益以百分点计，最大回撤用小数表示。
def _result(excess=2.0, sharpe=1.0, drawdown=0.05):
    return {
        "excess_pct": excess,
        "strategy_return_pct": 3.0 + excess,
        "sharpe": sharpe,
        "max_drawdown": drawdown,
    }


# 按训练、候选测试、保守默认测试的顺序替换回测，禁止依赖真实行情。
def _optimize(monkeypatch, funds, results, tv_grid=None):
    backtest = Mock(side_effect=results)
    monkeypatch.setattr(optimizer, "_run_backtest", backtest)
    return optimizer.optimize_fund_class(
        funds, risk_class=RiskClass.HIGH, tv_grid=tv_grid or [0.18], fr_grid=[7]
    )


# 确认拒绝后推荐值回退到本类默认，保留覆盖信息且没有非有限数字。
def _assert_rejected(proposal, reason):
    default = class_default(RiskClass.HIGH)
    assert not proposal.passed
    assert any(reason in message for message in proposal.reasons)
    assert proposal.recommended_target_vol == default.target_vol
    assert proposal.recommended_friction_band_pp == default.friction_band_pp
    assert (proposal.train_days, proposal.test_days) == (300, 200)
    json.dumps(asdict(proposal), allow_nan=False)


# 无净值、全是短历史或切分天数不足时，不能回退到其他风险类的参数。
@pytest.mark.parametrize("days, reason", [(0, "无净值"), (59, "优化样本过少"), (300, "数据不足")])
def test_insufficient_history_uses_class_default(monkeypatch, funds, days, reason):
    funds[0]["nav_history"] = funds[0]["nav_history"][:days]
    proposal = _optimize(monkeypatch, funds, [])
    assert not proposal.passed
    assert reason in proposal.reasons[0]
    assert proposal.recommended_target_vol == class_default(RiskClass.HIGH).target_vol


# 模拟器缺少有效日市值时，零收益汇总不能作为有效对照。
@pytest.mark.parametrize("values", [[], [1000.0] * 119, [1000.0] * 119 + [float("nan")], [0.0] * 120])
def test_backtest_rejects_invalid_daily_values(monkeypatch, funds, values):
    window = SimpleNamespace(
        daily=[SimpleNamespace(total_value=value) for value in values],
        excess_return_pct=0.0,
        strategy_return_pct=0.0,
        strategy_max_drawdown_pct=0.0,
    )
    simulator = Mock()
    simulator.return_value.simulate.return_value.windows = {120: window}
    monkeypatch.setattr(optimizer, "Simulator", simulator)
    assert optimizer._run_backtest(funds, 0.18, 7, [120]) is None


# 训练全失败时不能索引空参数，也不能继续调用测试段。
@pytest.mark.parametrize("training", [None, {}, _result(sharpe=float("nan"))])
def test_training_without_valid_result(monkeypatch, funds, training):
    proposal = _optimize(monkeypatch, funds, [training])
    _assert_rejected(proposal, "训练段")
    assert proposal.best_target_vol == class_default(RiskClass.HIGH).target_vol


# 剔除一个损坏的训练结果后，仍可使用其余有效参数完成样本外验证。
def test_invalid_training_combination_is_skipped(monkeypatch, funds):
    invalid = _result(sharpe=10.0, drawdown=float("nan"))
    proposal = _optimize(
        monkeypatch, funds, [invalid, _result(), _result(), _result(1.0)], [0.15, 0.18]
    )
    assert proposal.passed
    assert proposal.recommended_target_vol == 0.18


# 任一组缺失时都不能用零参与比较，双缺失时分别报告原因。
@pytest.mark.parametrize("candidate, default, labels", [
    (None, _result(-1.0), ["候选"]),
    (_result(), None, ["保守默认"]),
    (None, None, ["候选", "保守默认"]),
])
def test_missing_test_result(monkeypatch, funds, candidate, default, labels):
    proposal = _optimize(monkeypatch, funds, [_result(), candidate, default])
    for label in labels:
        _assert_rejected(proposal, label)
    assert not any("增益" in note for note in proposal.notes)


# 校验候选和对照的核心指标，防止 NaN、无穷及空值绕过大小比较。
@pytest.mark.parametrize("index, label", [(1, "候选"), (2, "保守默认")])
@pytest.mark.parametrize("metric, value", [
    ("excess_pct", float("nan")),
    ("max_drawdown", float("-inf")),
    ("sharpe", float("inf")),
    ("strategy_return_pct", float("nan")),
    ("max_drawdown", None),
    ("max_drawdown", -0.01),
    ("sharpe", "缺失"),
])
def test_invalid_test_metric(monkeypatch, funds, index, label, metric, value):
    results = [_result(), _result(), _result(1.0)]
    results[index][metric] = value
    proposal = _optimize(monkeypatch, funds, results)
    _assert_rejected(proposal, label)
    assert not any("增益" in note for note in proposal.notes)


# 即便优于保守默认，候选持平或跑输持有也没有正超额。
@pytest.mark.parametrize("excess", [-1.0, 0.0])
def test_candidate_must_beat_holding(monkeypatch, funds, excess):
    proposal = _optimize(monkeypatch, funds, [_result(), _result(excess), _result(-2.0)])
    _assert_rejected(proposal, "持有")
    assert proposal.avg_test_excess_pct == excess


# 保留原有的相对增益和分类回撤硬约束。
@pytest.mark.parametrize("candidate, reason", [
    (_result(1.0), "保守默认"),
    (_result(drawdown=0.251), "最大回撤"),
])
def test_existing_rejection_rules(monkeypatch, funds, candidate, reason):
    proposal = _optimize(monkeypatch, funds, [_result(), candidate, _result(1.0)])
    _assert_rejected(proposal, reason)


# 两个基准均跑赢、回撤恰好达上限仍可通过，低夏普只做提示。
def test_valid_candidate_passes(monkeypatch, funds):
    candidate = _result(sharpe=0.2, drawdown=0.25)
    proposal = _optimize(monkeypatch, funds, [_result(), candidate, _result(1.0)])
    assert proposal.passed and not proposal.reasons
    assert proposal.recommended_target_vol == 0.18
    assert proposal.recommended_friction_band_pp == 7
    assert proposal.best_wfe == 0.2
    assert proposal.best_max_drawdown == 0.25
    assert proposal.avg_test_excess_pct == 2.0


# 模拟两只跨市场基金相差十天，训练与测试使用同一批净值日且无日期穿越。
def test_staggered_nav_windows_never_overlap(funds, monkeypatch):
    shifted = [NavPoint((date.fromisoformat(p.date) + timedelta(days=10)).isoformat(), p.nav)
               for p in funds[0]["nav_history"]]
    funds.append({"code": "SHIFT", "nav_history": list(reversed(shifted))})
    run = Mock(side_effect=[_result(), _result(2), _result(1)])
    monkeypatch.setattr(optimizer, "_run_backtest", run)
    result = optimizer.optimize_fund_class(funds, risk_class="medium", tv_grid=[.18], fr_grid=[7])
    assert result.passed and result.train_days + result.test_days == 490
    periods = []
    for call in run.call_args_list:
        a, b = call.args[0]
        dates = [p.date for p in a["nav_history"]]
        assert dates == [p.date for p in b["nav_history"]] == sorted(dates)
        periods.append(dates)
    assert periods[0][-1] < periods[1][0] and periods[1] == periods[2]


# 页面提供的 400 日入口可在保留最小训练窗口的同时留出 150 日检验。
def test_400_day_option_uses_minimum_train_window(funds, monkeypatch):
    funds[0]["nav_history"] = funds[0]["nav_history"][:400]
    proposal = _optimize(monkeypatch, funds, [_result(), _result(), _result(1)])
    assert (proposal.train_days, proposal.test_days) == (250, 150)
    assert proposal.passed


# 测试段波动变化不能改变训练时的风险类别。
def test_training_class_is_independent_of_later_volatility(funds):
    baseline = optimizer.training_risk_class(funds[0])
    for index, point in enumerate(funds[0]["nav_history"][300:]):
        point.nav = 2 if index % 2 else 1
    assert optimizer.training_risk_class(funds[0]) == baseline == RiskClass.LOW


# 重复日期和异常净值不计入通过条件。
@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), None, "重复日期"])
def test_invalid_nav_or_duplicate_date_fails_closed(funds, monkeypatch, bad):
    points = funds[0]["nav_history"]
    if bad == "重复日期":
        points[2].date = points[1].date
    else:
        points[2].nav = bad
    proposal = _optimize(monkeypatch, funds, [])
    assert not proposal.passed and "净值" in proposal.reasons[0]


# 只在既定风险类别波动范围内找参数。
def test_search_stays_within_class(funds, monkeypatch):
    proposal = _optimize(monkeypatch, funds, [], tv_grid=[.08, .35, float("nan")])
    assert not proposal.passed and "风险类别" in proposal.reasons[0]
