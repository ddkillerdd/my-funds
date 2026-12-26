"""只用合成持仓验证回撤、换手限制与可支付现金的先后顺序。"""
from types import SimpleNamespace as Row

import pytest

from engine.allocation import allocate_incremental_capital
from engine.analyzer import Analyzer
from engine.decision import build_position_action


# 小额仓位低于换手触发带，专门覆盖硬限制被覆盖的情形。
def _small_position(drawdown=-26):
    return Row(fund_code="A", current_mv=3, returns=None, trend=None, momentum=None, efficiency=None,
               risk=Row(annual_volatility_pct=20, current_drawdown_pct=drawdown, max_drawdown_pct=-30))


# 复用真实的组合分配逻辑并保留原动作对象，方便对比前后方向。
def _allocate(qi, action, cash=20):
    other = Row(fund_code="B", current_mv=97)
    report = Row(per_fund_diagnosis=[
        Row(fund_code="A", debate_summary=Row(action=action)),
        Row(fund_code="B", debate_summary=Row(action={"action": "reduce", "target_weight": .5})),
    ])
    Analyzer.__new__(Analyzer)._apply_incremental_allocation(report, [qi, other], Row(available_capital=cash))
    return report


# 硬回撤在换手限制和注入新资金之后仍有效。
@pytest.mark.parametrize("band", [0, 5, 10])
def test_hard_drawdown_precedes_friction_and_new_cash(band):
    qi = _small_position()
    act = build_position_action(qi, "sideways", .03, friction_band_pp=band, total_mv=100, current_mv=3)
    assert act["action"] == "sell" and not act["friction_held"]
    assert act["risk_hits"] == ["hard_drawdown_stop"]
    _allocate(qi, act)
    assert act["type"] == act["action"] == "sell"
    assert act["action_amount"] == -3 and act["target_amount"] == 0


# 即使上游错给买入，组合层也必须再次按原始风险度量核验。
def test_recheck_conflicting_upstream_buy():
    act = {"action": "buy", "target_weight": .4, "friction_held": True}
    _allocate(_small_position(), act)
    assert act["action"] == "sell" and act["action_amount"] == -3
    assert act["risk_hits"] == ["hard_drawdown_stop"] and not act["friction_held"]


# 原策略阈值严格大于25%，触发带冻结现有金额，不能借新增资金反向加仓。
@pytest.mark.parametrize("direction", ["hold", "reduce", "sell", "decrease", "watch", "unknown", None])
def test_no_reverse_buy_at_boundary(direction):
    act = {"action": direction, "target_weight": .03}
    _allocate(_small_position(-25), act)
    assert act["action"] == "hold" and act["action_amount"] == 0
    assert act["target_amount"] == 3 and act["change_weight_pp"] == 0


# 已知持有金额时，单基金层也不能把总资金的增长算成待买金额。
def test_hold_stays_fixed_before_portfolio_step():
    act = build_position_action(_small_position(-5), "sideways", .03, friction_band_pp=100,
                                total_mv=120, current_mv=3)
    assert act["friction_held"] and act["action"] == "hold"
    assert act["target_amount"] == act["current_amount"] == 3 and act["action_amount"] == 0


# 目标为全卖时，新增支出只能取自另行明确的现金，金额取整后仍不能超预算。
@pytest.mark.parametrize("cash", [0, .009, .01, .02, 1.22, 7.999, 20])
def test_rounding_never_creates_cash(cash):
    result = allocate_incremental_capital(current_mv={"A": 90, "B": 0, "C": 0, "D": 0},
                                         target_weight={"A": 0, "B": .34, "C": .33, "D": .33},
                                         available_capital=cash)
    paid = sum(max(0, row["action_amount"]) for row in result["per_fund"].values())
    assert round(paid, 2) == result["allocated_capital"] <= cash
    assert result["per_fund"]["A"]["action_amount"] == -90
    assert result["per_fund"]["B"]["target_weight"] <= cash / 90
    assert not result["fully_allocated"]


# 新资金缺失时，保持现值；权重缺失也不能被误解成清仓指令。
@pytest.mark.parametrize("target", [{}, {"A": None}])
def test_unspecified_target_is_not_redemption(target):
    result = allocate_incremental_capital(current_mv={"A": 100}, target_weight=target, available_capital=20,
                                         current_weight={"A": 1.0})
    assert result["per_fund"]["A"]["action_amount"] == 0


# 当外部现金足以稀释原持仓时，不能一面标注减仓一面增加金额。
def test_reduction_does_not_request_payment_in_standalone_decision():
    qi = _small_position(-5)
    qi.risk.annual_volatility_pct = 8
    qi.current_mv = 60
    act = build_position_action(qi, "sideways", .6, total_mv=200, current_mv=60)
    assert act["action"] == "hold" and act["action_amount"] == 0
    assert act["current_weight"] == act["target_weight"] == .3
    assert act["target_amount"] == 60


# 仅传现值而缺组合规模时仍可确定持有金额，不对零做除法。
def test_hold_with_only_current_amount():
    act = build_position_action(_small_position(-5), "sideways", .03, friction_band_pp=100, current_mv=3)
    assert act["action"] == "hold" and act["target_amount"] == 3
    assert act["current_weight"] == act["target_weight"] == .03


# 真实分析入口接收旧格式的非法资金时应完成降级，不能放行未分配金额。
def test_invalid_cash_marks_analysis_as_degraded():
    from engine.llm_client import LLMConfig
    from engine.models import PortfolioInput
    from .fixtures import make_holding

    analyzer = Analyzer(LLMConfig(api_base="http://127.0.0.1:1/v1", api_key="disabled"))
    holding = make_holding("mf", "合成货币基金", is_money=True, days=60)
    report = analyzer.analyze(PortfolioInput(holdings=[holding], available_capital="不可用"))
    assert "allocation_failed" in report.degradation.degraded_steps
    assert report.per_fund_diagnosis[0].debate_summary.action["action_amount"] == 0
    assert report._alloc_meta["available_capital"] == 0


# 组合分配失败不能继续展示早先未校验的金额。
def test_clear_unsafe_candidate_if_allocation_failed():
    act = {"action": "buy", "action_amount": 50, "target_amount": 53, "current_amount": 3}
    report = Row(per_fund_diagnosis=[Row(debate_summary=Row(action=act))])
    Analyzer._block_failed_allocation(report)
    assert act["action"] == act["type"] == "hold"
    assert act["action_amount"] == report._alloc_meta["allocated_capital"] == 0
    assert act["target_amount"] == 3
    assert not report._alloc_meta["fully_allocated"]
