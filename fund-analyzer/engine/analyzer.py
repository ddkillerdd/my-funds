"""
FundAnalyzer — Main Pipeline

5-step sequential analysis:
  Step 0: Quant computation (Python, <1s)
  Step 1: 4-viewpoint analysis per fund (LLM, ~16 calls)
  Step 2: Debate synthesis per fund (LLM, ~4 calls)
  Step 3: Portfolio synthesis (LLM, 1 call)
  Step 4: Cross-validation audit (LLM, 1 call)
  Step 5: Report assembly (Python)

Total: 5N+2 LLM calls for N active funds.
"""

from __future__ import annotations
import json
import math
import time
import logging
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional

from .models import (
    NavPoint,
    FundHolding,
    PortfolioInput,
    AnalysisReport,
    QuantIndicators,
    FundDiagnosis,
    PortfolioDiagnosis,
    GlobalConfidence,
    HistoricalComparison,
    HistoricalChange,
    Completeness,
    Degradation,
    PortfolioGroundTruth,
    CorrelationData,
    ConcentrationData,
    EfficientFrontierData,
    TrendViewDiagnosis,
    RiskViewDiagnosis,
    ValueViewDiagnosis,
    TechnicalViewDiagnosis,
    DebateSummary,
    Contradiction,
    DiagnosisItem,
    RebalanceSuggestion,
)
from .quant import compute_all, build_ground_truth
from .portfolio_quant import correlation_matrix, concentration, efficient_frontier
from .prompts import (
    build_fact_card,
    build_trend_prompt,
    build_risk_prompt,
    build_value_prompt,
    build_technical_prompt,
    build_debate_prompt,
    build_portfolio_prompt,
    build_cross_validation_prompt,
)
from .llm_client import (
    LLMConfig,
    LLMClient,
    LLMAuthenticationError,
    parse_json_response,
    validate_diagnosis_json,
    normalize_action,
    fallback_trend_diagnosis,
    fallback_risk_diagnosis,
    fallback_value_diagnosis,
    fallback_technical_diagnosis,
    fallback_debate,
)

from .allocation import allocate_incremental_capital, cash_to_cents, fit_target_weights_to_budget

# RFC-013: 动作确定性收敛（量化硬决策 + LLM 只解读）
from .decision import (
    score_views_quant,
    deterministic_action,
    merge_with_llm_explanation,
    build_position_action,
    hard_drawdown_stop,
    detect_regime as _detect_regime,
)

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))


# 只解析完整 JSON 对象并拒绝重复键，禁止从截断文本中提取局部对象。
def _strict_json_object(raw: str) -> Optional[dict]:
    # 检查 JSON 对象内部的重复键，避免静默覆盖审核字段。
    def reject_duplicate_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=reject_duplicate_pairs)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


# 将自由文本限制为摘要字段长度，防止审计提示被单条原文撑大。
def _summary_text(value: Any, limit: int = 180) -> str:
    return value[:limit] if isinstance(value, str) else ""


# 保留有限的诊断句子，不传递整个模型响应或嵌套对象。
def _summary_lines(value: Any, limit: int = 2) -> List[str]:
    if not isinstance(value, list):
        return []
    return [_summary_text(item) for item in value[:limit] if isinstance(item, str)]


# 组装逐基金审计摘要，按代码关联诊断和事实卡，不依赖列表顺序。
def _cross_validation_summary(report: AnalysisReport, per_fund_qi: List[QuantIndicators]) -> dict:
    facts_by_code = {}
    for qi in per_fund_qi:
        facts_by_code[qi.fund_code] = build_fact_card(qi)

    funds = []
    for fd in report.per_fund_diagnosis:
        views = {}
        for name in ("trend", "risk", "value", "technical"):
            view = getattr(fd, f"{name}_view", None)
            if view is None:
                views[name] = None
                continue
            views[name] = {
                "score": view.overall_score,
                "confidence": view.confidence,
                "judgments": [
                    {"claim": _summary_text(getattr(item, "claim", "")),
                     "evidence": _summary_text(getattr(item, "evidence", ""))}
                    for item in (view.diagnosis or [])[:2]
                ],
                "key_risk": _summary_text(view.key_risk),
            }
        debate = fd.debate_summary
        action = debate.action if debate and isinstance(debate.action, dict) else {}
        risk_hits = action.get("risk_hits", [])
        risk_hits = [_summary_text(item, 40) for item in risk_hits[:8] if isinstance(item, str)] if isinstance(risk_hits, list) else []
        funds.append({
            "fund_code": _summary_text(fd.fund_code, 32),
            "date": _summary_text(getattr(fd.ground_truth, "current_nav_date", ""), 32),
            "quality": _summary_text(getattr(fd.ground_truth, "data_quality", ""), 32),
            "degraded": bool(fd.degraded),
            "degraded_steps": [_summary_text(x, 80) for x in (fd.degraded_steps or [])[:8] if isinstance(x, str)],
            "views": views,
            "debate": None if debate is None else {
                "health_score": debate.health_score,
                "confidence": debate.confidence,
                "consensus_level": debate.consensus_level,
                "contradictions": [
                    {"views": _summary_lines(getattr(item, "views", []), 4),
                     "issue": _summary_text(getattr(item, "issue", "")),
                     "severity": _summary_text(getattr(item, "severity", ""), 24)}
                    for item in (debate.contradictions or [])[:3]
                ],
                "risks": _summary_lines(debate.risks, 3),
                "quant_action": {
                    key: (risk_hits if key == "risk_hits" else action.get(key))
                    for key in ("action", "type", "action_amount", "target_amount", "current_amount",
                                "target_weight", "target_weight_pct", "risk_hits") if key in action
                },
            },
            "fact_card": facts_by_code.get(fd.fund_code, "事实卡缺失"),
        })

    ground = report.ground_truth
    portfolio = report.portfolio_diagnosis
    return {
        "portfolio_totals": None if ground is None else {
            "total_market_value": ground.total_market_value, "total_cost": ground.total_cost,
            "total_pnl": ground.total_pnl, "total_pnl_pct": ground.total_pnl_pct,
            "holding_count": ground.holding_count, "active_count": ground.active_count,
            "data_start_date": ground.data_start_date, "data_end_date": ground.data_end_date,
            "quality": ground.overall_data_quality,
        },
        "portfolio_diagnosis": None if portfolio is None else {
            "health_score": portfolio.overall_health_score,
            "concentration_risk": portfolio.concentration_risk,
            "correlation_issues": portfolio.correlation_issues[:8],
            "efficient_frontier": portfolio.efficient_frontier_analysis,
            "strengths": _summary_lines(portfolio.strengths, 4),
            "weaknesses": _summary_lines(portfolio.weaknesses, 4),
        },
        "input_complete": (
            bool(per_fund_qi) and bool(report.per_fund_diagnosis)
            and len(facts_by_code) == len(per_fund_qi) == len(funds)
            == len({fd.fund_code for fd in report.per_fund_diagnosis})
            and {qi.fund_code for qi in per_fund_qi}
            == {fd.fund_code for fd in report.per_fund_diagnosis}
        ),
        "funds": funds,
    }


# 只接受有限的实数，避免布尔值、字符串和非有限数进入置信度与完整度计算。
def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# 校验模型输出的分值，不把越界值裁剪成有效判断。
def _valid_score(value: Any, upper: int = 1) -> bool:
    return _finite_number(value) and 0 <= value <= upper


# 只接收四个单视角具备必要诊断内容的模型回应。
def _checked_diagnosis(raw: str, role: str) -> Optional[dict]:
    data = parse_json_response(raw)
    if not data or validate_diagnosis_json(data, role) or not _valid_score(data.get("confidence")):
        return None
    for item in data["diagnosis"]:
        if not isinstance(item, dict) or not _valid_score(item.get("confidence")):
            return None
    return data


# 校验辩论结构，避免错误列表或对象在报告序列化阶段破坏输出。
def _valid_debate_structure(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    if not all(_valid_score(data.get(key)) for key in ("confidence", "consensus_level")):
        return False
    if not _valid_score(data.get("health_score"), 100):
        return False
    if not isinstance(data.get("action"), dict):
        return False
    if any(key in data["action"] and not isinstance(data["action"][key], str)
           for key in ("reasoning", "type", "action")):
        return False
    if any(key in data and not isinstance(data[key], str) for key in ("consensus_label", "health_label")):
        return False
    for key in ("strengths", "risks"):
        if not isinstance(data.get(key), list) or any(not isinstance(item, str) for item in data[key]):
            return False
    for key in ("uncertainties", "conflict_models"):
        if key in data and (not isinstance(data[key], list) or any(not isinstance(item, str) for item in data[key])):
            return False
    contradictions = data.get("contradictions")
    if not isinstance(contradictions, list):
        return False
    for item in contradictions:
        if (not isinstance(item, dict) or set(item) - {"views", "issue", "severity", "resolution"}
                or not isinstance(item.get("views"), list)
                or any(not isinstance(view, str) for view in item["views"])
                or not isinstance(item.get("issue"), str)
                or ("resolution" in item and not isinstance(item["resolution"], str))
                or item.get("severity") not in ("minor", "moderate", "major")):
            return False
    reliability = data.get("model_reliability", {})
    if not isinstance(reliability, dict) or any(not _valid_score(value) for value in reliability.values()):
        return False
    return True


# 按实际计算窗口核对决策所需的数据，货币基金不参与技术面分析。
def _required_indicators(qi: QuantIndicators) -> dict[str, bool]:
    checks = {"current_mv": _finite_number(qi.current_mv) and qi.current_mv >= 0}
    if qi.is_money_fund:
        return checks
    days = qi.nav_history_days
    checks.update(
        nav=_finite_number(qi.current_nav) and qi.current_nav > 0,
        nav_date=isinstance(qi.current_nav_date, str) and bool(qi.current_nav_date.strip()),
        nav_history=days >= 20,
    )
    if days < 20:
        return checks

    # 与 quant.py 的计算窗口一致。基准、索提诺等可选指标不影响完整度。
    volatility = qi.risk.annual_volatility_pct
    checks.update(
        trend_strength=_valid_score(qi.trend.trend_strength, 100),
        ma_status=qi.trend.ma_status in ("above_all", "above_short", "mixed", "below_short", "below_all"),
        rsi=_valid_score(qi.momentum.rsi_14, 100),
        volatility=_finite_number(volatility) and volatility >= 0,
        max_drawdown=_finite_number(qi.risk.max_drawdown_pct),
        current_drawdown=_finite_number(qi.risk.current_drawdown_pct),
    )
    if days >= 26:
        checks["macd_signal"] = bool(qi.macd.signal and qi.macd.signal != "unknown")
    # 夏普需要至少 30 个收益样本；零波动时该比率没有定义。
    if days >= 31 and volatility != 0:
        checks["sharpe"] = _finite_number(qi.efficiency.sharpe_ratio)
    if days > 60:
        checks["annual_return"] = _finite_number(qi.returns.annual_return_pct)
    # 年化收益与近一年收益口径不同，后者是方向模型所用的 252 个区间真实涨跌幅。
    if days >= 253:
        checks["return_1y"] = _finite_number(qi.returns.return_1y_pct)
    return checks


# 逐基金累计应有与实际具备的指标，缺项保留在引擎内，接口仅输出比例与降级步骤。
def _measure_completeness(report: AnalysisReport, degraded_steps: List[str]) -> Completeness:
    result = Completeness(data_quality_label=report.ground_truth.overall_data_quality)
    for fd in report.per_fund_diagnosis:
        checks = _required_indicators(fd.ground_truth)
        missing = [name for name, valid in checks.items() if not valid]
        result.total_indicators_expected += len(checks)
        result.total_indicators_computed += len(checks) - len(missing)
        if missing:
            result.missing_indicators.append({"fund_code": fd.fund_code, "fields": missing})
            step = f"quant_{fd.fund_code}"
            fd.degraded = True
            fd.degraded_steps.append(step)
            degraded_steps.append(step)
    if result.total_indicators_expected:
        pct = result.total_indicators_computed * 100 / result.total_indicators_expected
        result.completeness_pct = min(99.9, round(pct, 1)) if result.missing_indicators else 100.0
    return result


class Analyzer:
    """Main analysis engine."""

    def __init__(self, llm_config: LLMConfig,
                 strategy_configs: Optional[Dict[str, "FundStrategyConfig"]] = None):
        """
        Args:
            llm_config: LLM 配置。
            strategy_configs: 按 fund_code 映射的、经批准生效的策略参数(RFC-017 自适应)。
                为 None 或缺失某基金时, 用保守默认参数(行为与之前完全一致)。
        """
        self.llm = LLMClient(llm_config)
        self.strategy_configs = strategy_configs or {}
        self.config = llm_config

    def _configured_fallback_model(self, current_model: str) -> str:
        """在配置模型链中返回首个不同模型，支持主备双向回退。"""
        candidates = [
            *self.llm.config.fallback_models,
            self.llm.config.primary_model,
        ]
        for candidate in candidates:
            if candidate and candidate != current_model:
                return candidate
        return current_model

    # 编排各基金的量化分析、模型解读与交叉验证，汇总质量和降级状态。
    def analyze(self, portfolio: PortfolioInput) -> AnalysisReport:
        """
        Run complete analysis pipeline.

        Args:
            portfolio: PortfolioInput with holdings + nav_history populated.

        Returns:
            AnalysisReport — complete structured report.
        """
        start_time = time.time()
        report = AnalysisReport()

        # ==========================================================
        # Step 0: Quant computation
        # ==========================================================
        quant_start = time.time()
        ground = build_ground_truth(portfolio.holdings)
        per_fund_qi: List[QuantIndicators] = ground.pop("per_fund")

        # Portfolio-level quant
        corr = correlation_matrix(portfolio.holdings)
        conc = concentration(portfolio.holdings)
        ef = efficient_frontier(portfolio.holdings)

        report.data_duration_seconds = round(time.time() - quant_start, 2)

        # RFC-006 方案D / RFC-009 Phase C: 市场基准对比
        # Populate qi.peer_benchmark for each active fund when an index series
        # is available, so the fact card can frame risk/return vs the大盘.
        if portfolio.benchmark_nav_history:
            benchmark_points = [
                (getattr(p, "date", "") or "", float(p.nav))
                for p in portfolio.benchmark_nav_history if p.nav is not None
            ]
            _benchmarked = 0
            for qi in per_fund_qi:
                try:
                    from .market_data import compute_peer_benchmark
                    pb = compute_peer_benchmark(qi, benchmark_points)
                    if pb is not None:
                        _benchmarked += 1
                except Exception as e:
                    logger.debug("peer_benchmark skipped for %s: %s",
                                 qi.fund_code, e)
            if _benchmarked:
                logger.info("peer_benchmark populated for %d funds", _benchmarked)

        # Build portfolio ground truth
        report.ground_truth = PortfolioGroundTruth(
            **ground,
            correlation=corr,
            concentration=conc,
            efficient_frontier=ef,
        )

        # ==========================================================
        # Identify active vs money-fund holdings
        # ==========================================================
        active_funds = [
            (h, qi) for h, qi in zip(portfolio.holdings, per_fund_qi)
            if not h.is_money_fund
        ]
        money_funds = [
            (h, qi) for h, qi in zip(portfolio.holdings, per_fund_qi)
            if h.is_money_fund
        ]

        degraded_steps_all: List[str] = []
        # 预估与组合层统一按分取整。输入异常时先不增加资金，组合分配复核时按失败处理。
        raw_cash = portfolio.available_capital if portfolio.available_capital is not None else portfolio.total_capital
        try:
            extra_cash = cash_to_cents(raw_cash) / 100
        except (ValueError, TypeError, ArithmeticError):
            extra_cash = 0.0

        # ==========================================================
        # Step 1-2: Per-fund analysis (4 viewpoints + debate)
        # ==========================================================
        # Money funds get skipped — no LLM analysis needed
        for holding, qi in money_funds:
            fd = FundDiagnosis(
                fund_code=holding.fund_code,
                fund_name=holding.fund_name,
                ground_truth=qi,
                trend_view=TrendViewDiagnosis(
                    overall_score=50,
                    diagnosis=[DiagnosisItem(
                        claim="货币基金，风险极低，无需深度分析",
                        confidence=1.0,
                        evidence="(is_money_fund=True)",
                        sentiment="neutral",
                    )],
                    key_risk="通胀侵蚀购买力",
                    key_opportunity="流动性充裕",
                    confidence=1.0,
                    trend_direction="sideways",
                ),
                risk_view=RiskViewDiagnosis(
                    overall_score=5,
                    risk_level="low",
                    diagnosis=[DiagnosisItem(claim="货币基金，波动率接近零", confidence=1.0, evidence="(is_money_fund=True)", sentiment="positive")],
                    key_risk="",
                    key_opportunity="",
                    confidence=1.0,
                ),
                value_view=ValueViewDiagnosis(
                    overall_score=40,
                    diagnosis=[DiagnosisItem(claim="货币基金收益偏低但零风险", confidence=1.0, evidence="(is_money_fund=True)", sentiment="neutral")],
                    key_risk="",
                    key_opportunity="",
                    confidence=1.0,
                ),
                technical_view=TechnicalViewDiagnosis(
                    overall_score=50,
                    diagnosis=[DiagnosisItem(claim="货币基金无技术面分析价值", confidence=1.0, evidence="(is_money_fund=True)", sentiment="neutral")],
                    key_risk="",
                    key_opportunity="",
                    confidence=1.0,
                ),
                debate_summary=DebateSummary(
                    contradictions=[],
                    consensus_level=1.0,
                    consensus_label="full_consensus",
                    health_score=50,
                    health_label="中性（货币基金）",
                    strengths=["几乎零风险", "流动性好"],
                    risks=["收益率低于通胀"],
                    action=normalize_action({"type": "hold", "confidence": 0.9, "reasoning": "货币基金适合作为流动性储备"}),
                    confidence=1.0,
                ),
            )
            report.per_fund_diagnosis.append(fd)

        # Active funds — full LLM analysis
        for holding, qi in active_funds:
            fd = FundDiagnosis(
                fund_code=holding.fund_code,
                fund_name=holding.fund_name,
                ground_truth=qi,
            )

            # Skip if nav history is too short
            if qi.nav_history_days < 20:
                fd.trend_view = TrendViewDiagnosis(
                    overall_score=40,
                    diagnosis=[DiagnosisItem(
                        claim=f"净值历史仅{qi.nav_history_days}天，不足以进行趋势分析",
                        confidence=0.5,
                        evidence=f"(nav_history_days={qi.nav_history_days})",
                        sentiment="neutral",
                    )],
                    key_risk="数据不足",
                    key_opportunity="",
                    confidence=0.3,
                    uncertainties=["净值历史不足20天"],
                )
                # Fill other views similarly minimal
                fd.risk_view = RiskViewDiagnosis(
                    overall_score=50, risk_level="unknown",
                    diagnosis=[DiagnosisItem(claim="数据不足，无法评估风险", confidence=0.3, evidence="", sentiment="neutral")],
                    confidence=0.3, uncertainties=["净值历史不足20天"],
                )
                fd.value_view = ValueViewDiagnosis(
                    overall_score=50,
                    diagnosis=[DiagnosisItem(claim="数据不足，无法评估价值", confidence=0.3, evidence="", sentiment="neutral")],
                    confidence=0.3, uncertainties=["净值历史不足20天"],
                )
                fd.technical_view = TechnicalViewDiagnosis(
                    overall_score=50,
                    diagnosis=[DiagnosisItem(claim="数据不足，无法进行技术分析", confidence=0.3, evidence="", sentiment="neutral")],
                    confidence=0.3, uncertainties=["净值历史不足20天"],
                )
                fd.debate_summary = DebateSummary(
                    contradictions=[], consensus_level=0.3, consensus_label="partial_disagreement",
                    health_score=40, health_label="无法评估",
                    strengths=[], risks=["数据严重不足"],
                    action=normalize_action({"type": "hold", "confidence": 0.3, "reasoning": "数据不足，建议观望"}),
                    confidence=0.2,
                    uncertainties=["净值历史不足20天"],
                )
                fd.degraded = True
                fd.degraded_steps = ["all_views"]
                degraded_steps_all.append(f"all_views_{holding.fund_code}")
                report.per_fund_diagnosis.append(fd)
                continue

            # === 4 Viewpoint Analysis ===
            views = self._analyze_4_views(qi)
            fd.trend_view = views.get("trend")
            fd.risk_view = views.get("risk")
            fd.value_view = views.get("value")
            fd.technical_view = views.get("technical")
            model_sources = views.get("_model_sources", {})

            # Track degradation
            for vname in ["trend", "risk", "value", "technical"]:
                v = views.get(vname)
                if v and v.uncertainties and any("LLM调用失败" in u for u in v.uncertainties):
                    fd.degraded = True
                    fd.degraded_steps.append(f"{vname}_{holding.fund_code}")
                    degraded_steps_all.append(f"{vname}_{holding.fund_code}")

            # === Debate (with model sources for cross-model comparison) ===
            if fd.trend_view and fd.risk_view and fd.value_view and fd.technical_view:
                # RFC-021: 金额基准 = 现有总持仓 + 可用增量资金(目标盘子);
                # current_mv 传该基金真实现有市值。组合级增量分配在分析完所有
                # 基金后统一精修 target_amount/action_amount (见 Step 2 末尾)。
                _current_total = float(ground.get("total_market_value", 0) or 0)
                _amount_scale = _current_total + extra_cash
                fd.debate_summary = self._debate_synthesis(
                    qi,
                    fd.trend_view,
                    fd.risk_view,
                    fd.value_view,
                    fd.technical_view,
                    model_sources=model_sources,
                    total_mv=_amount_scale,
                    current_mv=float(qi.current_mv or 0),
                    strategy_config=self.strategy_configs.get(holding.fund_code),
                )
            else:
                # All views failed → pure calculation fallback
                data = fallback_debate(qi, {}, {}, {}, {})
                fd.debate_summary = DebateSummary(
                    health_score=50, health_label="无法评估", confidence=0.3,
                    model_sources=model_sources, model_reliability={}, conflict_models=[],
                )
                fd.degraded = True

            if fd.debate_summary and fd.debate_summary.uncertainties and any("LLM调用失败" in u for u in fd.debate_summary.uncertainties):
                fd.degraded = True
                fd.degraded_steps.append(f"debate_{holding.fund_code}")
                degraded_steps_all.append(f"debate_{holding.fund_code}")

            report.per_fund_diagnosis.append(fd)

        # ==========================================================
        # Step 2.5: RFC-021 组合级增量资金分配修正
        # 用现有持仓市值 + 可用增量资金, 统一重算每只基金的目标持有金额
        # 与操作金额(加/减多少元)。修正旧逻辑把可用资金误当组合总市值的缺陷。
        # ==========================================================
        try:
            self._apply_incremental_allocation(report, per_fund_qi, portfolio)
        except Exception as _aerr:  # noqa: BLE001
            logger.warning("组合分配无法核验，操作金额归零 (%s)", type(_aerr).__name__)
            degraded_steps_all.append("allocation_failed")
            self._block_failed_allocation(report)

        # ==========================================================
        # Step 3: Portfolio synthesis
        # ==========================================================
        report.portfolio_diagnosis = self._portfolio_synthesis(
            portfolio, per_fund_qi, report.per_fund_diagnosis, report.ground_truth
        )

        # ==========================================================
        # Step 4: Cross-validation (skip if all degraded)
        # ==========================================================
        if len(degraded_steps_all) < self.llm.call_count * 0.5:
            # Worth doing cross-validation
            report.confidence = self._cross_validate(report, per_fund_qi, portfolio.holdings)
        else:
            report.confidence = GlobalConfidence(
                cross_validation_status="skipped",
                overall_label="未交叉验证",
                warnings=["可供交叉验证的分析不足，已跳过验证"],
                suggestion="请核对数据和模型分析状态",
            )
        if report.confidence.cross_validation_status != "passed":
            degraded_steps_all.append("cross_val")

        # ==========================================================
        # Step 5: Assemble meta fields
        # ==========================================================
        report.generated_at = datetime.now(CST).isoformat()
        report.analysis_duration_seconds = round(time.time() - start_time, 1)
        report.model = self.config.primary_model
        report.model_chain = self.llm.models_used
        report.model_roles = self.llm.config.model_assignments
        report.llm_call_count = self.llm.call_count
        report.llm_failure_count = self.llm.failure_count
        report.llm_fallback_count = self.llm.fallback_count

        report.completeness = _measure_completeness(report, degraded_steps_all)

        # Degradation
        impact = "none"
        if len(degraded_steps_all) > 0:
            ratio = len(degraded_steps_all) / max(1, len(active_funds) * 5)
            impact = "severe" if ratio > 0.5 else "moderate" if ratio > 0.25 else "minor"
        report.degradation = Degradation(
            any_degraded=len(degraded_steps_all) > 0,
            degraded_steps=list(dict.fromkeys(degraded_steps_all)),
            impact=impact,
        )

        # Historical comparison (if previous reports exist)
        if portfolio.previous_report_id:
            report.historical_comparison = self._build_historical_comparison(
                portfolio, report
            )

        return report

    # ==========================================================
    #  PRIVATE METHODS
    # ==========================================================

    # 分别校验四个视角的解读，未取得有效诊断时沿用量化降级路径。
    def _analyze_4_views(self, qi: QuantIndicators) -> Dict[str, Any]:
        """Run 4 independent viewpoint analyses — each possibly with a different model.

        每个视角均读取统一模型配置中的角色分配。
        单视角失败时按配置模型链回退，全部失败才进入纯计算降级。
        """
        results = {}
        # Track which model was actually used for each view
        model_sources: Dict[str, str] = {}

        # RFC-013: 四视角分数改确定性量化（LLM 不再打分，只提供解读叙事）
        _vs = score_views_quant(qi)

        # --- 趋势视角：配置角色模型 → 配置备用模型 → 纯计算 ---
        trend_model = self.llm.config.model_assignments.get("trend", self.llm.config.primary_model)
        trend_fallback = self._configured_fallback_model(trend_model)
        try:
            prompt = build_trend_prompt(qi)
            try:
                raw = self.llm.call(prompt, temperature=0.3, max_tokens=3072, json_mode=True,
                                     step_label=f"trend_{qi.fund_code}", model=trend_model)
                model_sources["trend"] = trend_model
            except Exception:
                if trend_fallback == trend_model:
                    raise
                logger.info(f"Trend model {trend_model} failed, falling back to {trend_fallback}")
                raw = self.llm.call(prompt, temperature=0.3, max_tokens=3072, json_mode=True,
                                     step_label=f"trend_{qi.fund_code}_fb", model=trend_fallback)
                model_sources["trend"] = trend_fallback
            data = _checked_diagnosis(raw, "trend")
            if data:
                results["trend"] = TrendViewDiagnosis(
                    overall_score=_vs["trend"],
                    trend_direction=data.get("trend_direction", "unknown"),
                    trend_strength_label=data.get("trend_strength_label", ""),
                    diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                    key_risk=data.get("key_risk", ""),
                    key_opportunity=data.get("key_opportunity", ""),
                    confidence=data.get("confidence", 0.5),
                    uncertainties=data.get("uncertainties", []),
                )
            else:
                raise ValueError("Failed to parse JSON")
        except Exception as e:
            logger.warning(f"Trend view failed for {qi.fund_code}: {e}")
            model_sources["trend"] = "fallback_calc"
            data = fallback_trend_diagnosis(qi)
            results["trend"] = TrendViewDiagnosis(
                overall_score=_vs["trend"],
                trend_direction=data.get("trend_direction", "unknown"),
                trend_strength_label=data.get("trend_strength_label", ""),
                diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                key_risk=data.get("key_risk", ""),
                key_opportunity=data.get("key_opportunity", ""),
                confidence=data.get("confidence", 0.4),
                uncertainties=data.get("uncertainties", []),
            )

        # --- 风险视角：配置角色模型 → 配置备用模型 → 纯计算 ---
        risk_model = self.llm.config.model_assignments.get("risk", self.llm.config.primary_model)
        risk_fallback = self._configured_fallback_model(risk_model)
        try:
            prompt = build_risk_prompt(qi)
            try:
                raw = self.llm.call(prompt, temperature=0.3, max_tokens=3072, json_mode=True,
                                     step_label=f"risk_{qi.fund_code}", model=risk_model)
                model_sources["risk"] = risk_model
            except Exception:
                if risk_fallback == risk_model:
                    raise
                raw = self.llm.call(prompt, temperature=0.3, max_tokens=3072, json_mode=True,
                                     step_label=f"risk_{qi.fund_code}_fb", model=risk_fallback)
                model_sources["risk"] = risk_fallback
            data = _checked_diagnosis(raw, "risk")
            if data:
                results["risk"] = RiskViewDiagnosis(
                    overall_score=_vs["risk"],
                    risk_level=data.get("risk_level", "unknown"),
                    diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                    key_risk=data.get("key_risk", ""),
                    key_opportunity=data.get("key_opportunity", ""),
                    confidence=data.get("confidence", 0.5),
                    uncertainties=data.get("uncertainties", []),
                )
            else:
                raise ValueError("Failed to parse JSON")
        except Exception as e:
            logger.warning(f"Risk view failed for {qi.fund_code}: {e}")
            model_sources["risk"] = "fallback_calc"
            data = fallback_risk_diagnosis(qi)
            results["risk"] = RiskViewDiagnosis(
                overall_score=_vs["risk"],
                risk_level=data.get("risk_level", "unknown"),
                diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                key_risk=data.get("key_risk", ""),
                key_opportunity=data.get("key_opportunity", ""),
                confidence=data.get("confidence", 0.4),
                uncertainties=data.get("uncertainties", []),
            )

        # --- 价值视角：配置角色模型 → 配置备用模型 → 纯计算 ---
        value_model = self.llm.config.model_assignments.get("value", self.llm.config.primary_model)
        value_fallback = self._configured_fallback_model(value_model)
        try:
            prompt = build_value_prompt(qi)
            try:
                raw = self.llm.call(prompt, temperature=0.2, max_tokens=3072, json_mode=True,
                                     step_label=f"value_{qi.fund_code}", model=value_model)
                model_sources["value"] = value_model
            except Exception:
                if value_fallback == value_model:
                    raise
                logger.info(f"Value {value_model} failed, falling back to {value_fallback}")
                raw = self.llm.call(prompt, temperature=0.2, max_tokens=3072, json_mode=True,
                                     step_label=f"value_{qi.fund_code}_fb", model=value_fallback)
                model_sources["value"] = value_fallback
            data = _checked_diagnosis(raw, "value")
            if data:
                results["value"] = ValueViewDiagnosis(
                    overall_score=_vs["value"],
                    diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                    key_risk=data.get("key_risk", ""),
                    key_opportunity=data.get("key_opportunity", ""),
                    confidence=data.get("confidence", 0.5),
                    uncertainties=data.get("uncertainties", []),
                )
            else:
                raise ValueError("Failed to parse JSON")
        except Exception as e:
            logger.warning(f"Value view failed for {qi.fund_code}: {e}")
            model_sources["value"] = "fallback_calc"
            data = fallback_value_diagnosis(qi)
            results["value"] = ValueViewDiagnosis(
                overall_score=_vs["value"],
                diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                key_risk=data.get("key_risk", ""),
                key_opportunity=data.get("key_opportunity", ""),
                confidence=data.get("confidence", 0.4),
                uncertainties=data.get("uncertainties", []),
            )

        # --- 技术视角：配置角色模型 → 配置备用模型 → 纯计算 ---
        tech_model = self.llm.config.model_assignments.get("tech", self.llm.config.primary_model)
        tech_fallback = self._configured_fallback_model(tech_model)
        try:
            prompt = build_technical_prompt(qi)
            try:
                raw = self.llm.call(prompt, temperature=0.3, max_tokens=3072, json_mode=True,
                                     step_label=f"tech_{qi.fund_code}", model=tech_model)
                model_sources["tech"] = tech_model
            except Exception:
                if tech_fallback == tech_model:
                    raise
                raw = self.llm.call(prompt, temperature=0.3, max_tokens=3072, json_mode=True,
                                     step_label=f"tech_{qi.fund_code}_fb", model=tech_fallback)
                model_sources["tech"] = tech_fallback
            data = _checked_diagnosis(raw, "technical")
            if data:
                results["technical"] = TechnicalViewDiagnosis(
                    overall_score=_vs["tech"],
                    diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                    key_risk=data.get("key_risk", ""),
                    key_opportunity=data.get("key_opportunity", ""),
                    confidence=data.get("confidence", 0.5),
                    uncertainties=data.get("uncertainties", []),
                )
            else:
                raise ValueError("Failed to parse JSON")
        except Exception as e:
            logger.warning(f"Technical view failed for {qi.fund_code}: {e}")
            model_sources["tech"] = "fallback_calc"
            data = fallback_technical_diagnosis(qi)
            results["technical"] = TechnicalViewDiagnosis(
                overall_score=_vs["tech"],
                diagnosis=[DiagnosisItem(**d) for d in data.get("diagnosis", []) if isinstance(d, dict)],
                key_risk=data.get("key_risk", ""),
                key_opportunity=data.get("key_opportunity", ""),
                confidence=data.get("confidence", 0.4),
                uncertainties=data.get("uncertainties", []),
            )

        # Stash model sources for later use
        results["_model_sources"] = model_sources
        return results

    def _detect_fund_regime(self, qi: QuantIndicators) -> str:
        """RFC-013: 单基金层面的市场状态感知（牛/熊/震荡）。

        纯确定性、无 LLM，基于已有量化事实（趋势方向 + 最大回撤 + Sharpe + 超额收益）
        推断基金所处市场状态，用于 regime-aware 动作调节。数据不足时回退 "sideways"。

        ⚠️ 已知局限：单基金推断，非真实 5 大指数广度。
        待接入 batch_fetch_indexes 的真实指数序列后升级为组合级 regime（RFC-013 可选增强）。
        """
        if qi is None:
            return "sideways"
        trend_dir = qi.trend.trend_direction if qi.trend else "unknown"
        max_dd = abs(qi.risk.max_drawdown_pct or 0) if qi.risk else 0
        sharpe = qi.efficiency.sharpe_ratio if qi.efficiency and qi.efficiency.sharpe_ratio is not None else 0.0
        pb = qi.peer_benchmark
        excess = pb.excess_6m if pb else None

        # 牛：趋势向上 且（超额收益为正 或 回撤不深且Sharpe为正）
        if trend_dir == "up":
            if excess is not None and excess < -3:
                return "sideways"  # 逆市上涨但跑输基准，谨慎
            if excess is not None and excess >= 0:
                return "bull"
            # 无基准数据：用回撤+Sharpe 佐证
            if max_dd < 12 and sharpe > 0.3:
                return "bull"
            return "sideways"

        # 熊：趋势向下 且 深回撤 或 负Sharpe（从严）
        if trend_dir == "down":
            if max_dd >= 15 or sharpe < 0:
                return "bear"
            return "sideways"

        return "sideways"

    # 汇总经校验的模型解读，保留量化动作的唯一决策权。
    def _debate_synthesis(
        self,
        qi: QuantIndicators,
        trend: TrendViewDiagnosis,
        risk: RiskViewDiagnosis,
        value: ValueViewDiagnosis,
        technical: TechnicalViewDiagnosis,
        model_sources: Optional[Dict[str, str]] = None,
        total_mv: float = 0.0,
        current_mv: float = 0.0,
        strategy_config: Optional["FundStrategyConfig"] = None,
    ) -> DebateSummary:
        """Run debate synthesis with model-source-aware prompt.

        RFC-005：辩论视角使用配置的角色模型，并按统一模型链回退。
        Two-layer check: signal-level contradictions + model-level reliability.
        """
        debate_model = self.llm.config.model_assignments.get("debate", self.llm.config.primary_model)
        debate_fallback = self._configured_fallback_model(debate_model)
        model_sources = model_sources or {}

        # RFC-013/RFC-014: 动作确定性收敛——先算量化动作（regime-aware，幂等），
        # LLM 只做解读。RFC-014 主路径升级为 PositionAction（含 target_weight 目标仓位）。
        regime = self._detect_fund_regime(qi)
        # mv_ratio 是百分数(如 31.5=31.5%), build_position_action 需要十进制(0~1)
        mv_pct = float(qi.mv_ratio or 0.0)
        current_weight = mv_pct / 100.0
        _kw = {}
        if strategy_config is not None:
            _kw["target_vol"] = strategy_config.target_vol
            _kw["friction_band_pp"] = strategy_config.friction_band_pp
        quant_action = build_position_action(qi, regime, current_weight, total_mv=total_mv,
                                             current_mv=current_mv, **_kw)

        try:
            # Build model-source-enriched prompt
            source_info = "\n".join(f"- {k} viewpoint: {v}" for k, v in model_sources.items())
            prompt = build_debate_prompt(
                qi,
                trend=json.dumps(trend.__dict__, default=str, ensure_ascii=False, indent=2),
                risk=json.dumps(risk.__dict__, default=str, ensure_ascii=False, indent=2),
                value=json.dumps(value.__dict__, default=str, ensure_ascii=False, indent=2),
                technical=json.dumps(technical.__dict__, default=str, ensure_ascii=False, indent=2),
            )
            # Inject model source context into debate prompt
            prompt += f"\n\n## 模型来源（不同视角由不同AI模型分析）\n{source_info}\n\n请检查：不同模型的判断是否存在系统性偏差？（例如某个模型在回撤极大的基金上仍然给高分）"

            candidates = [debate_model] + ([debate_fallback] if debate_fallback != debate_model else [])
            data = None
            for index, candidate_model in enumerate(candidates):
                try:
                    candidate_prompt = prompt
                    if index:
                        candidate_prompt += "\n\n备用输出要求：严格返回完整 JSON 对象；保留矛盾、共识、健康分、优势、风险和置信度。action 仅作说明，禁止给出或改写量化金额与仓位。"
                    raw = self.llm.call(
                        candidate_prompt, temperature=0.1, max_tokens=3072, json_mode=True,
                        step_label=f"debate_{qi.fund_code}" if not index else f"debate_{qi.fund_code}_fb",
                        model=candidate_model,
                    )
                    candidate_data = _strict_json_object(raw)
                    if not candidate_data or not _valid_debate_structure(candidate_data):
                        raise ValueError("invalid debate object")
                    data = candidate_data
                    break
                except LLMAuthenticationError:
                    logger.warning("Debate authentication failed; backup stopped")
                    break
                except Exception as exc:
                    logger.warning("Debate candidate failed: category=%s", type(exc).__name__)

            if data:
                # 量化动作锁死，LLM 输出降级为解释/矛盾标注
                final_action = merge_with_llm_explanation(quant_action, data)
                final_action["regime"] = regime
                return DebateSummary(
                    contradictions=[
                        Contradiction(**c) for c in data.get("contradictions", [])
                        if isinstance(c, dict) and "views" in c
                    ],
                    consensus_level=data.get("consensus_level", 0.5),
                    consensus_label=data.get("consensus_label", "unknown"),
                    health_score=data.get("health_score", 50),
                    health_label=data.get("health_label", ""),
                    strengths=data.get("strengths", []),
                    risks=data.get("risks", []),
                    action=normalize_action(final_action),
                    confidence=data.get("confidence", 0.5),
                    uncertainties=data.get("uncertainties", []),
                    # v5: model-level reliability
                    model_sources=model_sources,
                    model_reliability=data.get("model_reliability",
                        {v: 0.7 if "fallback" not in v else 0.4 for v in set(model_sources.values())}),
                    conflict_models=data.get("conflict_models", []),
                )
            else:
                raise ValueError("Failed to parse JSON")
        except Exception as e:
            logger.warning("Debate synthesis failed: category=%s", type(e).__name__)
            data = fallback_debate(qi, trend.__dict__, risk.__dict__, value.__dict__, technical.__dict__)
            final_action = merge_with_llm_explanation(quant_action, data.get("action") or {})
            final_action["regime"] = regime
            return DebateSummary(
                contradictions=[Contradiction(**c) for c in data.get("contradictions", []) if isinstance(c, dict)],
                consensus_level=data.get("consensus_level", 0.5),
                consensus_label=data.get("consensus_label", "unknown"),
                health_score=data.get("health_score", 50),
                health_label=data.get("health_label", ""),
                strengths=data.get("strengths", []),
                risks=data.get("risks", []),
                action=normalize_action(final_action),
                confidence=data.get("confidence", 0.4),
                uncertainties=data.get("uncertainties", []),
                model_sources=model_sources,
                model_reliability={v: 0.4 for v in set(model_sources.values())},
                conflict_models=[],
            )

    # 分配出错后不保留未经现金校验的单只建议。
    @staticmethod
    def _block_failed_allocation(report):
        for fd in report.per_fund_diagnosis:
            act = fd.debate_summary.action if fd.debate_summary else None
            if isinstance(act, dict):
                act.update(action="hold", type="hold", action_label="持有", action_amount=0.0,
                           target_amount=act.get("current_amount"), allocated_capital=0.0,
                           target_weight=act.get("current_weight"), target_weight_pct=None,
                           change_weight_pp=0.0, reason="组合资金分配无法核验，暂停操作")
        report._alloc_meta = {"available_capital": 0.0, "allocated_capital": 0.0,
                              "fully_allocated": False, "notes": ["组合资金分配无法核验"]}

    # 以真实持仓和当前可用现金重算组合建议。
    def _apply_incremental_allocation(
        self,
        report: "AnalysisReport",
        per_fund_qi: List[QuantIndicators],
        portfolio: PortfolioInput,
    ) -> None:
        """RFC-021: 组合级增量资金分配修正。

        修正旧 RFC-020 把「可用增量资金」误当「组合总市值」作金额基数的缺陷:
            - current_amount 现直接用该基金真实现有市值 (qi.current_mv)
            - target_amount  = (现有总持仓 + 可用增量) × target_weight (风险调整后)
            - action_amount  = target_amount - current_amount (>0 加 / <0 减)
            增量不足时按风险调整后的 ideal_amount 比例压缩, 避免超额分配。
        """
        avail = portfolio.available_capital
        if avail is None:
            avail = portfolio.total_capital
        available_capital = cash_to_cents(avail) / 100

        # 汇总各基金 current_mv 与 target_weight (来自 quant_action)
        current_mv: Dict[str, float] = {}
        target_weight: Dict[str, float] = {}
        qi_by_code: Dict[str, QuantIndicators] = {}
        for qi in per_fund_qi:
            qi_by_code[qi.fund_code] = qi
            current_mv[qi.fund_code] = float(getattr(qi, "current_mv", 0) or 0)

        # 新增资金稀释当前权重，持有和减仓不允许因此反向买入。
        allocation_scale = sum(current_mv.values()) + available_capital
        current_weight = {
            code: (value / allocation_scale if allocation_scale > 0 else 0.0)
            for code, value in current_mv.items()
        }
        for fd in report.per_fund_diagnosis:
            act = fd.debate_summary.action if fd.debate_summary else None
            if not act:
                continue
            code = fd.fund_code
            direction = act.get("action") or act.get("type")
            hits = act.get("risk_hits") or []
            if hard_drawdown_stop(qi_by_code[code]) or "hard_drawdown_stop" in hits:
                target_weight[code] = 0.0
                act.update(action="sell", friction_held=False,
                           risk_hits=list(dict.fromkeys([*hits, "hard_drawdown_stop"])))
            elif act.get("friction_held") or direction not in {"buy", "increase", "add", "reduce", "decrease", "sell"}:
                continue
            elif act.get("target_weight") is not None:
                if isinstance(act["target_weight"], bool):
                    raise ValueError("目标权重不能为布尔值")
                tw = float(act["target_weight"])
                if not math.isfinite(tw) or not 0 <= tw <= 1:
                    raise ValueError("目标权重异常")
                if direction in {"reduce", "decrease", "sell"}:
                    tw = min(tw, current_weight[code])
                target_weight[code] = tw
        target_weight = fit_target_weights_to_budget(
            current_weight=current_weight,
            target_weight=target_weight,
            codes=list(current_mv),
        )

        alloc = allocate_incremental_capital(
            current_mv=current_mv,
            target_weight=target_weight,
            available_capital=available_capital,
            current_weight=current_weight,
        )

        # 把分配结果写回每个诊断的 action (仅当该基金有分配条目)
        for fd in report.per_fund_diagnosis:
            if not fd.debate_summary or not fd.debate_summary.action:
                continue
            pf = alloc["per_fund"].get(fd.fund_code)
            if pf is None:
                continue
            act = fd.debate_summary.action
            act["current_mv"] = pf["current_mv"]
            act["target_amount"] = pf["target_amount"]
            act["action_amount"] = pf["action_amount"]
            act["current_amount"] = pf["current_mv"]
            act["current_weight"] = round(current_weight[fd.fund_code], 4)
            act["total_scale"] = alloc["total_scale"]
            act["target_weight"] = pf["target_weight"]
            act["target_weight_pct"] = round(pf["target_weight"] * 100, 1)
            act["allocated_capital"] = alloc["allocated_capital"]
            act["change_weight_pp"] = round((pf["target_weight"] - act["current_weight"]) * 100, 2)
            if pf["action_amount"] > 0:
                act["action"] = "buy" if act.get("action") == "buy" else "increase"
            elif pf["action_amount"] < 0:
                act["action"] = "sell" if pf["target_amount"] == 0 else "reduce"
            else:
                act["action"] = "hold"
                act["change_weight_pp"] = 0.0
            act["type"] = act["action"]
            act["action_label"] = {
                "buy": "买入", "increase": "加仓", "hold": "持有",
                "reduce": "减仓", "sell": "卖出",
            }.get(act.get("action"), "持有")
            # 追加分配说明到 reason
            _note = " | ".join(filter(None, alloc["notes"]))
            if _note and "增量" not in (act.get("reason") or ""):
                act["reason"] = ((act.get("reason") or "") + f" [{_note}]").strip()

        # 附加到报告(组合层), 供前端展示增量分配摘要
        report._alloc_meta = {  # type: ignore[attr-defined]
            "total_scale": alloc["total_scale"],
            "available_capital": round(available_capital, 2),
            "allocated_capital": alloc["allocated_capital"],
            "fully_allocated": alloc["fully_allocated"],
            "notes": alloc["notes"],
        }

    def _portfolio_synthesis(
        self,
        portfolio: PortfolioInput,
        per_fund_qi: List[QuantIndicators],
        fund_diagnoses: List[FundDiagnosis],
        ground: PortfolioGroundTruth,
    ) -> PortfolioDiagnosis:
        """Synthesize portfolio-level diagnosis."""
        # Build portfolio data string

        # ==========================================================
        # 组合诊断：纯量化计算（B 方案，不依赖 LLM，杜绝 NIM 超时/残缺返回）
        # 数据源：集中度 + 有效前沿 + 盈亏 + 相关性，全部来自 PortfolioGroundTruth
        # ==========================================================
        concentration = ground.concentration
        frontier = ground.efficient_frontier
        corr = ground.correlation

        # ---- 1) 整体健康分（量化加权） ----
        # 满分100，从以下维度扣分：集中度过高、偏离有效前沿、负盈亏、数据不足
        score = 100.0
        deductions = []

        # 集中度扣分
        if concentration and isinstance(concentration.hhi_index, (int, float)):
            hhi = concentration.hhi_index
            if hhi >= 0.5:
                score -= 30; deductions.append("集中度极高(HHI≥0.5)")
            elif hhi >= 0.3:
                score -= 18; deductions.append("集中度偏高(HHI≥0.3)")
            elif hhi >= 0.15:
                score -= 6; deductions.append("集中度中等")
        elif concentration:
            lab = concentration.hhi_label
            if lab == "high":
                score -= 22; deductions.append("集中度偏高")
            elif lab == "extreme":
                score -= 30; deductions.append("集中度极高")
            elif lab == "moderate":
                score -= 6; deductions.append("集中度中等")

        # 有效前沿偏移扣分
        if frontier and isinstance(frontier.distance_to_frontier_pct, (int, float)):
            dist = abs(frontier.distance_to_frontier_pct)
            if dist > 3.0:
                score -= 20; deductions.append(f"偏离有效前沿{dist:.1f}%")
            elif dist > 1.0:
                score -= 10; deductions.append(f"轻微偏离有效前沿{dist:.1f}%")

        # 盈亏扣分/加分
        if isinstance(ground.total_pnl_pct, (int, float)):
            if ground.total_pnl_pct < -10:
                score -= 15; deductions.append(f"累计亏损{ground.total_pnl_pct:.1f}%")
            elif ground.total_pnl_pct < 0:
                score -= 5; deductions.append("持浮亏")

        # 数据质量
        if ground.overall_data_quality in ("sparse", "insufficient"):
            score -= 12; deductions.append("数据稀疏")

        overall_health_score = int(max(0, min(100, score)))
        if overall_health_score >= 80:
            health_label = "稳健"
        elif overall_health_score >= 65:
            health_label = "均衡"
        elif overall_health_score >= 50:
            health_label = "偏集中"
        elif overall_health_score >= 35:
            health_label = "需调整"
        else:
            health_label = "高风险"

        # ---- 2) 集中度风险（真实量化数字） ----
        concentration_risk = {}
        if concentration:
            def _fmt_pct(v):
                return f"{v:.1f}%" if isinstance(v, (int, float)) else "N/A"
            hhi_present = isinstance(concentration.hhi_index, (int, float))
            if hhi_present:
                detail = (
                    f"HHI={concentration.hhi_index:.4f}，前1大占比{_fmt_pct(concentration.top1_pct)}，"
                    f"前3大占比{_fmt_pct(concentration.top3_pct)}（{concentration.hhi_label}）"
                )
            else:
                detail = f"集中度标签: {concentration.hhi_label}"
            concentration_risk = {
                "detail": detail,
                "hhi_index": concentration.hhi_index,
                "hhi_label": concentration.hhi_label,
                "top1_pct": concentration.top1_pct,
                "top3_pct": concentration.top3_pct,
            }

        # ---- 3) 有效前沿分析（含调仓方向，DB 映射 rebalance_suggestion 用） ----
        efficient_frontier_analysis = {}
        rebalance_direction = "维持现状"
        if frontier:
            efficient_frontier_analysis = {
                "simulations": frontier.simulations,
                "optimal_sharpe_weights": frontier.optimal_sharpe_weights,
                "min_vol_weights": frontier.min_vol_weights,
                "current_risk": frontier.current_position_risk,
                "current_return": frontier.current_position_return,
                "distance_to_frontier_pct": frontier.distance_to_frontier_pct,
                "position_quality": frontier.position_quality,
            }
            # 与 rebalance_suggestions 门控一致：偏离有效前沿 >3% 才提示调仓
            if isinstance(frontier.distance_to_frontier_pct, (int, float)) and not math.isnan(frontier.distance_to_frontier_pct) and abs(frontier.distance_to_frontier_pct) > 3.0:
                rebalance_direction = (
                    "降低风险敞口" if (frontier.current_position_risk or 0) > 0.25
                    else "适度再平衡，贴近有效前沿"
                )
            elif frontier.position_quality in ("suboptimal", "poor"):
                rebalance_direction = "建议再平衡"
        efficient_frontier_analysis["rebalance_direction"] = rebalance_direction

        # ---- 4) 调仓建议（由最优Sharpe权重差值量化生成） ----
        # ---- 4) 调仓建议（由最优Sharpe权重差值量化生成；仅当组合显著偏离有效前沿时才给出） ----
        # 注意：rebalance_suggestions 会被后端当作用户的动作建议展示。
        # 若组合接近有效前沿（无需调仓），必须保持空列表，让 per-fund 的 quant_primary 决策主导，
        # 避免 rebalance 建议覆盖 RFC-013 的逐基决策（否则 regime/decision_source 会丢失）。
        rebalance_suggestions = []
        dist_to_frontier = (
            abs(frontier.distance_to_frontier_pct)
            if frontier and isinstance(frontier.distance_to_frontier_pct, (int, float)) and not math.isnan(frontier.distance_to_frontier_pct)
            else 0.0
        )
        if dist_to_frontier > 3.0 and frontier and frontier.optimal_sharpe_weights:
            total_w = sum(frontier.optimal_sharpe_weights.values()) or 1.0
            for code, opt_w in frontier.optimal_sharpe_weights.items():
                opt_share = opt_w / total_w * 100.0
                action = "increase" if opt_share > 20 else "decrease" if opt_share < 5 else "hold"
                rebalance_suggestions.append(
                    RebalanceSuggestion(
                        fund_code=code,
                        action=action,
                        target_ratio=round(opt_share, 1),
                        change_pct=0.0,  # 方向已由 action 表达，差值不强行估算
                        reason=f"最优Sharpe权重{opt_share:.1f}%（偏离有效前沿{dist_to_frontier:.1f}%）",
                    )
                )

        # ---- 5) strengths / weaknesses（量化事实模板） ----
        strengths, weaknesses = [], []
        if ground.total_pnl_pct and ground.total_pnl_pct > 0:
            strengths.append(f"组合累计盈利{ground.total_pnl_pct:.2f}%")
        if frontier and frontier.position_quality in ("optimal", "near_optimal"):
            strengths.append(f"组合接近有效前沿({frontier.position_quality})")
        if concentration and isinstance(concentration.top3_pct, (int, float)):
            if concentration.top3_pct <= 60:
                strengths.append(f"持仓分散度尚可(前3大{concentration.top3_pct:.1f}%)")
        if deductions:
            weaknesses = deductions[:3]
        if concentration and isinstance(concentration.top3_pct, (int, float)) and concentration.top3_pct > 70:
            weaknesses.append(f"前3大持仓占比过高({concentration.top3_pct:.1f}%)")
        if frontier and isinstance(frontier.distance_to_frontier_pct, (int, float)) and abs(frontier.distance_to_frontier_pct) > 3:
            weaknesses.append(f"大幅偏离有效前沿({frontier.distance_to_frontier_pct:.1f}%)")

        return PortfolioDiagnosis(
            overall_health_score=overall_health_score,
            health_label=health_label,
            concentration_risk=concentration_risk,
            correlation_issues=(
                [dict(p) for p in corr.high_corr_pairs][:3] if corr and corr.high_corr_pairs else []
            ),
            efficient_frontier_analysis=efficient_frontier_analysis,
            rebalance_suggestions=rebalance_suggestions,
            strengths=strengths or ["组合数据完整"],
            weaknesses=weaknesses or ["无明显短板"],
            confidence=0.9,
            notes=["组合诊断由量化指标计算生成（集中度/有效前沿/盈亏），未使用LLM"],
        )



    # 保留明确的否决结论，只有调用异常或结果不合规时才尝试备用模型。
    def _cross_validate(
        self,
        report: AnalysisReport,
        per_fund_qi: List[QuantIndicators],
        holdings: List[FundHolding],
    ) -> GlobalConfidence:
        """Cross-validate the full report for contradictions and hallucinations."""
        try:
            # 准备材料失败时也必须给出明确的验证状态，保留此前已完成的分析。
            summary = _cross_validation_summary(report, per_fund_qi)
            if not summary["input_complete"]:
                raise ValueError("cross-validation input mismatch")
            report_text = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
            prompt = build_cross_validation_prompt(report_text, "逐基金事实卡已包含于摘要。")
            # 交叉验证只使用统一配置中的模型，禁止回退到代码内过期模型。
            crossval_primary = self.llm.config.model_assignments.get(
                "cross_val", self.llm.config.primary_model
            )
            crossval_models = [crossval_primary]
            crossval_fallback = self._configured_fallback_model(crossval_primary)
            if crossval_fallback != crossval_primary:
                crossval_models.append(crossval_fallback)
            audit_result = None
            for model_index, m in enumerate(crossval_models):
                try:
                    candidate_prompt = (prompt if model_index == 0 else
                                        build_cross_validation_prompt(report_text, "逐基金事实卡已包含于摘要。", compact=True))
                    raw = self.llm.call(candidate_prompt, temperature=0.0, max_tokens=3072, json_mode=True,
                                        step_label="cross_val", model=m)
                    data = _strict_json_object(raw) or {}
                    score = data.get("adjusted_overall_confidence")
                    accepted = data.get("overall_audit_pass")
                    denied = accepted is False or (accepted is True and _valid_score(score) and score <= 0.4)
                    if denied:
                        warnings = data.get("warnings", [])
                        if not isinstance(warnings, list) or any(not isinstance(x, str) for x in warnings):
                            warnings = []
                        score = score if _valid_score(score) else 0.0
                        warnings = [_summary_text(item, 180) for item in warnings[:8]]
                        passed = False
                    else:
                        allowed = {"overall_audit_pass", "adjusted_overall_confidence", "warnings"}
                        warnings = data.get("warnings", [])
                        if (set(data) - allowed or not {"overall_audit_pass", "adjusted_overall_confidence"}.issubset(data)
                                or not _valid_score(score) or accepted is not True
                                or not isinstance(warnings, list) or any(not isinstance(x, str) for x in warnings)):
                            raise ValueError("交叉验证缺少有效分值或审核结论")
                        passed = score > 0.4
                        warnings = [_summary_text(item, 180) for item in warnings[:8]]
                    audit_result = (score, passed, warnings)
                except LLMAuthenticationError:
                    logger.warning("交叉验证认证失败，已停止备用模型")
                    break
                except Exception as exc:  # noqa: BLE001
                    logger.warning("交叉验证候选失败，异常类别=%s", type(exc).__name__)
                    continue
                break
            if audit_result is not None:
                score, passed, warnings = audit_result
                return GlobalConfidence(
                    cross_validation_status="passed" if passed else "rejected",
                    overall=score,
                    overall_label=(
                        "交叉验证未通过" if not passed
                        else "高可信度" if score > 0.75
                        else "中等可信" if score > 0.5
                        else "低可信度"
                    ),
                    breakdown={
                        "data_quality": 0.8,
                        "analysis_consistency": score,
                        "model_capability": 0.65,
                    },
                    warnings=[_summary_text(item, 180) for item in warnings[:8]],
                    suggestion="" if passed else "请复核未通过交叉验证的分析",
                )
        except Exception as exc:
            logger.warning("交叉验证准备失败，异常类别=%s", type(exc).__name__)
        return GlobalConfidence(
            cross_validation_status="failed",
            overall_label="交叉验证失败",
            warnings=["交叉验证未取得有效结论"],
            suggestion="请稍后重新核验",
        )

    def _build_historical_comparison(
        self,
        portfolio: PortfolioInput,
        report: AnalysisReport,
    ) -> HistoricalComparison:
        """Compare current analysis with previous report(s)."""
        hc = HistoricalComparison()
        previous_reports = portfolio.previous_reports_json or []
        if not previous_reports:
            return hc

        prev = previous_reports[-1] if previous_reports else None
        if not prev:
            return hc

        hc.previous_report_id = prev.get("id")
        hc.previous_generated_at = prev.get("created_at")

        # Compare health scores
        prev_diagnoses = prev.get("report_json", {}).get("per_fund_diagnosis", [])
        for fd in report.per_fund_diagnosis:
            prev_fd = None
            for pfd in prev_diagnoses:
                if pfd.get("fund_code") == fd.fund_code:
                    prev_fd = pfd
                    break

            if prev_fd and fd.debate_summary:
                prev_health = prev_fd.get("debate_summary", {}).get("health_score")
                curr_health = fd.debate_summary.health_score
                if prev_health is not None and curr_health is not None:
                    delta = curr_health - prev_health
                    hc.changes.append(HistoricalChange(
                        fund_code=fd.fund_code,
                        dimension="health_score",
                        previous_value=prev_health,
                        current_value=curr_health,
                        delta=f"{'+' if delta >= 0 else ''}{delta}",
                        interpretation=(
                            "健康度改善" if delta > 3 else
                            "健康度下降" if delta < -3 else
                            "健康度基本持平"
                        ),
                    ))

        return hc


# ============================================================
#  TOP-LEVEL SHORTHAND
# ============================================================

def analyze(
    holdings: List[FundHolding],
    api_base: str,
    api_key: str,
    primary_model: str = "mimo-v2.5-pro",
    previous_report_id: Optional[int] = None,
    previous_reports_json: Optional[List[dict]] = None,
    benchmark_history: Optional[List[NavPoint]] = None,
) -> AnalysisReport:
    """
    Convenience function: analyze with minimal boilerplate.

    Args:
        holdings: List of FundHolding with nav_history populated
        api_base: OpenAI-compatible API base URL (e.g. http://127.0.0.1:8443/v1)
        api_key: API key
        primary_model: Model name
        previous_report_id: ID of previous report for comparison
        previous_reports_json: Previous report JSONs for historical comparison
        benchmark_history: Optional benchmark nav history

    Returns:
        AnalysisReport
    """
    config = LLMConfig(api_base=api_base, api_key=api_key, primary_model=primary_model)
    analyzer = Analyzer(config)
    portfolio = PortfolioInput(
        holdings=holdings,
        benchmark_nav_history=benchmark_history,
        previous_report_id=previous_report_id,
        previous_reports_json=previous_reports_json or [],
    )
    return analyzer.analyze(portfolio)
