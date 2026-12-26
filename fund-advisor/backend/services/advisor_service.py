"""AI Advisor Service — v3 集成 FundAnalyzer 引擎

架构: 委托给 fund-analyzer (独立包), 本文件仅做数据适配 + API 桥接

数据流:
  DB (FundHolding + FundNavHistory) → PortfolioInput → FundAnalyzer → AnalysisReport → API JSON

保留 v2 兼容:
  analyze(engine="v2") 使用旧引擎
  analyze(engine="v3") 使用 FundAnalyzer (默认)
"""

import json
import logging
import re
import time
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session
from sqlalchemy import select

from backend.config import get_settings
from backend.engine_bridge import ensure_engine_path
from backend.models.fund import Fund
from backend.models.holding import FundHolding
from backend.models.nav_history import FundNavHistory

# 确保可以 import fund_analyzer
ensure_engine_path()

from engine.models import (
    NavPoint, FundHolding as FAHolding, PortfolioInput, AnalysisReport,
    QuantIndicators, FundDiagnosis, PortfolioDiagnosis, GlobalConfidence,
    DebateSummary, TrendViewDiagnosis, RiskViewDiagnosis,
    ValueViewDiagnosis, TechnicalViewDiagnosis, DiagnosisItem,
    PortfolioGroundTruth, Completeness, Degradation,
)
from engine.action_mapping import normalize_action_name
from engine.analyzer import Analyzer
from engine.llm_client import LLMConfig

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


class AdvisorService:
    """AI 投资顾问 (v3 FundAnalyzer 集成版)"""

    def __init__(self, db: Session):
        self.db = db
        self.settings = get_settings()

    # ═══════════════════════════════════════════════════
    # 公有 API
    # ═══════════════════════════════════════════════════

    def analyze(self, model: str = None, engine: str = "v3") -> dict:
        """运行投资组合分析。

        Args:
            model: 保留兼容参数；v3 不覆盖统一环境模型配置
            engine: "v3" (默认, FundAnalyzer) 或 "v2" (旧引擎)

        Returns:
            dict: 分析报告 (v3 格式或 v2 格式)
        """
        if engine == "v2":
            return self._analyze_v2()

        return self._analyze_v3()

    def _build_llm_config(self) -> LLMConfig:
        """从统一 settings 解析模型链并构造 FundAnalyzer 配置。"""
        primary_model = (self.settings.ANALYZER_PRIMARY_MODEL or "").strip()
        if not primary_model:
            raise ValueError("ANALYZER_PRIMARY_MODEL 不能为空")

        fallback_models = []
        for candidate in (self.settings.ANALYZER_FALLBACK_MODELS or "").split(","):
            model_name = candidate.strip()
            if model_name and model_name != primary_model and model_name not in fallback_models:
                fallback_models.append(model_name)

        llm_fallback_models = fallback_models or [primary_model]
        secondary_model = fallback_models[0] if fallback_models else primary_model
        model_assignments = {
            "trend": primary_model,
            "risk": primary_model,
            "value": primary_model,
            "tech": primary_model,
            "portfolio": primary_model,
            "debate": secondary_model,
            "cross_val": secondary_model,
        }
        return LLMConfig(
            api_base=self.settings.NEWAPI_BASE_URL,
            api_key=self.settings.NEWAPI_API_KEY,
            primary_model=primary_model,
            fallback_models=llm_fallback_models,
            default_timeout=45.0,
            fallback_timeout=60.0,
            model_assignments=model_assignments,
        )

    def _analyze_v3(self) -> dict:
        """v3: 使用 FundAnalyzer 引擎"""
        t0 = time.time()

        # 1. 从 DB 加载数据 → PortfolioInput
        portfolio_input = self._build_portfolio_input()
        if not portfolio_input.holdings:
            return {"error": "no_holdings", "message": "没有持仓数据"}

        # 2. 创建 Analyzer 并执行；所有角色统一使用环境模型配置。
        config = self._build_llm_config()
        analyzer = Analyzer(config)
        # RFC-017 自适应: 为各持仓基金注入经用户确认(approved)的生效策略参数;
        # 无则用保守默认(Analyzer 内部处理)。透明展示到报告, 便于核对。
        _strategy_map = {}
        _strategy_shown = {}
        try:
            from backend.services.adaptive_service import AdaptiveService
            _adaptive = AdaptiveService(self.db)
            for h in portfolio_input.holdings:
                try:
                    _cfg = _adaptive.get_active_config(h.fund_code)
                except Exception:  # noqa: BLE001
                    continue
                _strategy_map[h.fund_code] = _cfg
                _strategy_shown[h.fund_code] = {
                    "risk_class": _cfg.risk_class,
                    "target_vol": _cfg.target_vol,
                    "friction_band_pp": _cfg.friction_band_pp,
                    "source": _cfg.source,
                    "note": _cfg.note,
                }
            analyzer = Analyzer(config, strategy_configs=_strategy_map)
        except Exception as e:  # noqa: BLE001
            logger.warning("adaptive strategy injection failed, use defaults: %s", e)
            analyzer = Analyzer(config)
        report = analyzer.analyze(portfolio_input)

        # 3. 转换为 API JSON
        result = self._report_to_api_json(report, t0)

        # 用户资金纪律必须由应用代码强制执行，不能只依赖模型或任务提示词。
        try:
            from backend.services.execution_policy import apply_execution_policy_from_db
            result = apply_execution_policy_from_db(
                self.db,
                result,
                today=datetime.now(SHANGHAI_TZ).date(),
                daily_limit=self.settings.DAILY_BUY_LIMIT_RMB,
                monthly_limit=self.settings.MONTHLY_BUY_LIMIT_RMB,
                decision_time=self.settings.ADVISOR_DECISION_TIME,
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("execution policy failed; report is fail-closed: %s", e)
            from backend.services.execution_policy import fail_closed_execution_policy
            result = fail_closed_execution_policy(result)

        # RFC-017: 报告展示当前生效的策略参数(自适应透明性)
        if _strategy_shown:
            result["adaptive_strategy"] = _strategy_shown

        # RFC-012: 在线学习反馈 → 附加到报告（报告可见的历史命中率）
        try:
            from backend.services.backtest_service import BacktestService
            fb = BacktestService(self.db).get_feedback()
            if fb.has_evidence and fb.prompt_hint:
                result["backtest_feedback"] = {
                    "prompt_hint": fb.prompt_hint,
                    "action_hit_rates": fb.action_hit_rates,
                }
        except Exception as e:  # noqa: BLE001
            logger.warning("backtest feedback enrich failed: %s", e)

        return result

    def _analyze_v2(self) -> dict:
        """v2: 使用旧的分析引擎 (逐基金 prompt + 合成 + 反方)"""
        from backend.services.facts_computer import compute_portfolio_facts
        facts = compute_portfolio_facts(self.db)

        # 简化版 v2 — 复用旧逻辑
        fund_analyses = self._step1_per_fund_analysis_v2(facts)
        synthesis = self._step2_synthesis_v2(facts, fund_analyses)
        debate = {"passed": True, "severity": "none", "issues": []}

        return self._step4_assemble_v2(facts, fund_analyses, synthesis, debate, time.time())

    # ═══════════════════════════════════════════════════
    # 数据适配: DB → FundAnalyzer PortfolioInput
    # ═══════════════════════════════════════════════════

    def _build_portfolio_input(self) -> PortfolioInput:
        """从 DB 读取持仓 + 净值历史，构建 PortfolioInput"""
        holdings = self._load_holdings_from_db()
        if not holdings:
            return PortfolioInput(holdings=[])

        fa_holdings = []

        # ── 按基金去重聚合 (RFC-015 数据基建) ────────────────────────────
        # 同一 fund_code 可能在 fund_holdings 有多个账户/多笔持仓(如 018044 被拆
        # MANUAL_ + ALIPAY_ 两条)。旧逻辑逐行生成 FAHolding → 引擎把它当两只
        # 独立基金重复分析、权重重复计算。这里按 fund_code 合并:
        #   - shares: 所有行累加
        #   - current_mv: 实时市值 = Σ(shares_i × latest_nav), 无最新净值才用导入快照
        #   - cost: 有 cost_nav 的行加权累加, 保留成本
        agg = {}  # fund_code -> dict
        for h, f in holdings:
            code = h.fund_code
            if code not in agg:
                agg[code] = {
                    "name": h.fund_name,
                    "ftype": f.fund_type if f else "未知",
                    "shares": 0.0,
                    "current_mv": 0.0,
                    "cost": 0.0,
                    "ref": None,  # 任一行引用(取 nav_history 用)
                }
            a = agg[code]
            shares = float(h.shares or 0)
            a["shares"] += shares
            # 当前市值: 优先最新净值实时算, 否则用导入快照
            if f and f.latest_nav and shares:
                a["current_mv"] += shares * float(f.latest_nav)
            elif h.market_value:
                a["current_mv"] += float(h.market_value)
            # 成本: 有 cost_nav 才计
            if h.cost_nav and shares:
                a["cost"] += shares * float(h.cost_nav)
            if a["ref"] is None:
                a["ref"] = h

        total_mv = 0.0
        for code, a in agg.items():
            # 判断货币基金
            is_money = code in self._money_fund_codes()
            # 加载净值历史(同基金各账户一致, 用任一引用即可)
            nav_history = (
                self._load_nav_history(code)
                if not is_money
                else self._load_nav_history(code)
            )
            fa_holdings.append(
                FAHolding(
                    fund_code=code,
                    fund_name=a["name"],
                    fund_type=a["ftype"],
                    current_mv=round(a["current_mv"], 2),
                    cost=round(a["cost"], 2),
                    mv_ratio=0.0,
                    is_money_fund=is_money,
                    nav_history=nav_history,
                )
            )
            total_mv += a["current_mv"]

        # 计算占比
        if total_mv > 0:
            for h in fa_holdings:
                h.mv_ratio = round(h.current_mv / total_mv * 100, 1)

        # RFC-021: 用户在前端设置的「可用增量资金」(子弹)。与现有持仓市值分开:
        # 目标盘子 = Σ current_mv + available_capital。未设置则退回 None(引擎用现有市值)。
        # 旧字段 total_capital 保留兼容(现等价于可用资金)。
        from backend.services.config_service import get_available_capital
        available_capital = get_available_capital(self.db)

        benchmark_points = None
        try:
            from backend.services.index_bindings import fetch_benchmark_points
            points = fetch_benchmark_points(limit=500)
            if points:
                benchmark_points = [
                    NavPoint(date=d, nav=float(v)) for d, v in points if v is not None
                ]
        except Exception:  # noqa: BLE001
            benchmark_points = None

        return PortfolioInput(
            holdings=fa_holdings,
            total_capital=available_capital,
            available_capital=available_capital,
            benchmark_nav_history=benchmark_points,
        )

    def _load_holdings_from_db(self):
        """加载活跃持仓 (status=1) + 关联基金信息"""
        rows = self.db.execute(
            select(FundHolding, Fund)
            .outerjoin(Fund, FundHolding.fund_code == Fund.fund_code)
            .where(FundHolding.status == 1)
        ).all()
        return rows

    def _money_fund_codes(self) -> set:
        rows = self.db.execute(
            select(Fund.fund_code).where(Fund.fund_type == "货币型")
        ).scalars().all()
        return set(rows)

    # 一年动量需要 252 个收益区间，必须同时取得起点和终点。
    def _load_nav_history(self, fund_code: str, limit: int = 253) -> List[NavPoint]:
        """按时间升序返回最近的净值，较短历史保持实际长度。"""
        rows = self.db.execute(
            select(FundNavHistory.nav_date, FundNavHistory.unit_nav)
            .where(FundNavHistory.fund_code == fund_code)
            # 先取最新记录，再恢复为时间升序供指标计算使用。
            .order_by(FundNavHistory.nav_date.desc())
            .limit(limit)
        ).all()
        # 真实数据库已在 SQL 层 LIMIT；切片兼容伪造 Session，确保窗口边界仍可靠。
        rows = list(reversed(rows))[-limit:]

        return [
            NavPoint(
                date=str(r.nav_date) if r.nav_date else "",
                nav=float(r.unit_nav),
            )
            for r in rows
        ]

    # ═══════════════════════════════════════════════════
    # 报告格式转换: AnalysisReport → API JSON
    # ═══════════════════════════════════════════════════

    def _extract_actions(self, report: AnalysisReport) -> list[dict]:
        """从报告提取动作列表（RFC-014 单一权威：per-fund PositionAction）。

        动作唯一来源 = 每只基金 debate_summary.action 的 PositionAction。
        组合层 rebalance_suggestions 不再作为操作动作来源（只作组合诊断参考区），
        根治历史「actions 与 holdings_health 互相矛盾」的根因。
        """
        # fund_code -> nav at advice (from ground_truth / fund info)
        nav_by_code: dict[str, float] = {}
        for fd in report.per_fund_diagnosis:
            qi = getattr(fd, "ground_truth", None)
            nav = getattr(qi, "current_nav", None)
            if nav is not None:
                # API JSON 只能接收基础数值，不能把 Decimal 直接交给 json.dumps。
                nav_by_code[fd.fund_code] = float(nav)

        actions = []
        for fd in report.per_fund_diagnosis:
            ds = fd.debate_summary
            if not ds:
                # 无 debate_summary 时给安全兜底（应极罕见）
                actions.append({
                    "fund_code": fd.fund_code,
                    "fund_name": fd.fund_name,
                    "action": "hold",
                    "action_label": "持有",
                    "priority": "low",
                    "reason": "暂无决策数据",
                    "target_weight_pct": None,
                    "change_weight_pp": None,
                    "decision_source": "quant_primary",
                    "regime": None,
                    "nav": nav_by_code.get(fd.fund_code),
                })
                continue

            a_dict = ds.action if isinstance(ds.action, dict) else {}
            is_position = "target_weight" in a_dict

            # RFC-014 字段优先（PositionAction），旧 dict 回退
            action = normalize_action_name(
                a_dict.get("action", a_dict.get("type", "hold")) or "hold"
            )
            action_label = a_dict.get("action_label") or {
                "buy": "买入", "increase": "加仓", "hold": "持有",
                "reduce": "减仓", "decrease": "减仓", "sell": "卖出",
            }.get(action, action)
            change_pct = a_dict.get("change_pct")
            if not is_position:
                change_pct = change_pct if change_pct is not None else 0.0

            actions.append({
                "fund_code": fd.fund_code,
                "fund_name": fd.fund_name,
                "action": action,
                "action_label": action_label,
                "priority": "high" if action in ("sell", "buy") else "medium" if action in ("reduce", "decrease", "increase") else "low",
                "reason": a_dict.get("reason", a_dict.get("reasoning", "") or ""),
                # RFC-014: 目标仓位/变化 + 绝对金额(元)
                "current_weight": a_dict.get("current_weight"),
                "target_weight": a_dict.get("target_weight"),
                "target_weight_pct": a_dict.get("target_weight_pct"),
                "change_weight_pp": a_dict.get("change_weight_pp"),
                "change_pct": change_pct,
                "target_amount": a_dict.get("target_amount"),
                "current_amount": a_dict.get("current_amount"),
                "action_amount": a_dict.get("action_amount"),
                "risk_hits": a_dict.get("risk_hits") or [],
                "friction_held": a_dict.get("friction_held", False),
                "regime": a_dict.get("regime"),
                "decision_source": a_dict.get("decision_source", "quant_primary"),
                "note": a_dict.get("note"),
                "trigger_conditions": a_dict.get("trigger_conditions", []),
                "nav": nav_by_code.get(fd.fund_code),
            })
        return actions

    # 将新分析转换成接口报告，审核结论和置信度分开传递。
    def _report_to_api_json(self, report: AnalysisReport, t0: float) -> dict:
        """将 AnalysisReport 转换为 API 兼容的 JSON 格式"""

        gt = report.ground_truth

        # ---- 市场分析 ----
        # 提取所有基金的共识趋势方向
        directions = []
        for fd in report.per_fund_diagnosis:
            if fd.trend_view and fd.trend_view.trend_direction != "unknown":
                directions.append(fd.trend_view.trend_direction)
        up_count = directions.count("up") if directions else 0
        down_count = directions.count("down") if directions else 0
        if up_count > down_count:
            market_trend = f"上涨 (看多 {up_count}/{len(directions)})"
        elif down_count > up_count:
            market_trend = f"下跌 (看空 {down_count}/{len(directions)})"
        else:
            market_trend = "震荡/分歧"

        # 从组合诊断提取信号
        key_signals = []
        if report.portfolio_diagnosis:
            pd = report.portfolio_diagnosis
            if pd.concentration_risk:
                key_signals.append(f"集中度: {pd.concentration_risk.get('level', 'unknown')} ({pd.concentration_risk.get('detail', '')[:50]})")
            key_signals.extend(pd.strengths[:2])
            key_signals.extend(pd.weaknesses[:2])

        market_analysis = {
            "trend": market_trend,
            "key_signals": key_signals or ["分析完成"],
            "overall": report.portfolio_diagnosis.health_label if report.portfolio_diagnosis else "分析完成",
            "computed_signals": [],
        }

        # ---- 持仓健康度 ----
        holdings_health = []
        for fd in report.per_fund_diagnosis:
            ds = fd.debate_summary
            # 清洗 risks：去掉括号里的证据引用
            clean_risks = []
            if ds:
                for r in ds.risks[:3]:
                    # 去掉括号内证据引用：含等号或纯数字百分比
                    cleaned = re.sub(r'[（(][^）)]*(?:[=≈]|[-+]?\d)[^）)]*[）)]', '', r)
                    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
                    if cleaned:
                        clean_risks.append(cleaned)
            holdings_health.append({
                "fund_code": fd.fund_code,
                "fund_name": fd.fund_name,
                "health_score": ds.health_score if ds else 50,
                "health_diagnosis": ds.health_label if ds else "",
                "concerns": "; ".join(clean_risks) if ds else "",
                # RFC-014: 统一读 PositionAction（与 actions[] 同源），附中文标签
                "suggestion": (ds.action.get("action", ds.action.get("type", "hold"))
                                if ds and ds.action else "hold"),
                "suggestion_label": (ds.action.get("action_label")
                                      or {"buy": "买入", "increase": "加仓", "hold": "持有",
                                          "reduce": "减仓", "decrease": "减仓", "sell": "卖出"}.get(
                                              ds.action.get("action", "hold"), "持有")
                                      if ds and ds.action else "持有"),
                "target_weight_pct": ds.action.get("target_weight_pct") if ds and ds.action else None,
                "action_amount": ds.action.get("action_amount") if ds and ds.action else None,
                "target_amount": ds.action.get("target_amount") if ds and ds.action else None,
                "current_amount": ds.action.get("current_amount") if ds and ds.action else None,
                "current_mv": ds.action.get("current_mv") if ds and ds.action else None,
                "total_scale": ds.action.get("total_scale") if ds and ds.action else None,
                "allocated_capital": ds.action.get("allocated_capital") if ds and ds.action else None,
                "data_citations": [],
                # v3 新增字段
                "v3_consensus": ds.consensus_label if ds else "",
                "v3_contradictions": len(ds.contradictions) if ds else 0,
                "v3_strengths": ds.strengths[:3] if ds else [],
                "v3_risks": clean_risks if ds else [],
            })

        # ---- 操作建议 ----
        actions = self._extract_actions(report)

        # ---- 组合诊断 ----
        portfolio_diag = {
            "concentration_risk": "",
            "rebalance_suggestion": "",
            "overall_assessment": "",
            "overall_health_score": None,
            "overall_health_label": "",
            "strength": "",
            "weakness": "",
        }
        if report.portfolio_diagnosis:
            pd = report.portfolio_diagnosis
            portfolio_diag["concentration_risk"] = pd.concentration_risk.get("detail", "") if pd.concentration_risk else ""
            portfolio_diag["rebalance_suggestion"] = pd.efficient_frontier_analysis.get("rebalance_direction", "") if pd.efficient_frontier_analysis else ""
            portfolio_diag["overall_assessment"] = pd.health_label or ""
            portfolio_diag["overall_health_score"] = pd.overall_health_score
            portfolio_diag["overall_health_label"] = pd.health_label or ""
            portfolio_diag["strength"] = "; ".join(pd.strengths[:3]) if pd.strengths else ""
            portfolio_diag["weakness"] = "; ".join(pd.weaknesses[:3]) if pd.weaknesses else ""

        # ---- 交叉验证 ----
        cf = report.confidence
        audit_status = cf.cross_validation_status if cf else "skipped"
        debate_verdict = {
            "cross_validation_status": audit_status,
            "passed": audit_status == "passed",
            "severity": "low" if audit_status == "passed" and cf.overall > 0.5 else "medium",
            "issues": [],
            "recommendation": cf.suggestion if cf else "",
            "arbiter": None,
            # v3 新增
            "v3_overall_confidence": cf.overall if cf else 0.0,
            "v3_confidence_label": cf.overall_label if cf else "",
            "v3_warnings": cf.warnings if cf else [],
        }

        # 如果交叉验证发现了矛盾，填入 issues
        for fd in report.per_fund_diagnosis:
            if fd.debate_summary and fd.debate_summary.contradictions:
                for c in fd.debate_summary.contradictions:
                    debate_verdict["issues"].append({
                        "fund_code": fd.fund_code,
                        "finding": c.issue,
                        "fix_suggestion": c.resolution,
                    })

        # ---- 量化的真相 ----
        ground_truth = {
            "total_market_value": gt.total_market_value if gt else 0,
            "total_pnl": gt.total_pnl if gt else 0,
            "total_pnl_pct": gt.total_pnl_pct if gt else 0,
            "concentration_top3": gt.concentration.top3_pct if gt and gt.concentration else 0,
            "trend_state": "N/A",
            "trend_return": 0,
            "volatility": 0,
            "per_fund_summary": [],
            # v3 新增量化字段
            "v3_data_quality": gt.overall_data_quality if gt else "unknown",
            "v3_data_days": gt.data_days if gt else 0,
            "v3_correlation_avg": gt.correlation.avg_pairwise_corr if gt and gt.correlation else None,
            "v3_hhi": gt.concentration.hhi_index if gt and gt.concentration else None,
            "v3_frontier_quality": gt.efficient_frontier.position_quality if gt and gt.efficient_frontier else "unknown",
            "v3_frontier_distance": gt.efficient_frontier.distance_to_frontier_pct if gt and gt.efficient_frontier else None,
            "v3_optimal_weights": gt.efficient_frontier.optimal_sharpe_weights if gt and gt.efficient_frontier else {},
        }

        # 每基金量化摘要
        for fd in report.per_fund_diagnosis:
            qi = fd.ground_truth
            ground_truth["per_fund_summary"].append({
                "fund_code": fd.fund_code,
                "fund_name": fd.fund_name,
                "mv_ratio": qi.mv_ratio,
                "pnl_pct": qi.pnl_pct,
                "nav_change_pct": qi.trend.ma_deviation_pct if qi.trend else None,
                # v3 量化
                "v3_sharpe": qi.efficiency.sharpe_ratio if qi.efficiency else None,
                "v3_volatility": qi.risk.annual_volatility_pct if qi.risk else None,
                "v3_max_drawdown": qi.risk.max_drawdown_pct if qi.risk else None,
                "v3_trend_score": qi.trend.trend_strength if qi.trend else None,
                "v3_annual_return": qi.returns.annual_return_pct if qi.returns else None,
            })

        # ---- 每基金详细诊断 (v3 新增) ----
        per_fund_diagnosis = []
        for fd in report.per_fund_diagnosis:
            diag = {
                "fund_code": fd.fund_code,
                "fund_name": fd.fund_name,
            }

            if fd.trend_view:
                diag["trend"] = {
                    "score": fd.trend_view.overall_score,
                    "direction": fd.trend_view.trend_direction,
                    "strength_label": fd.trend_view.trend_strength_label,
                    "diagnosis": [
                        {"claim": d.claim, "confidence": d.confidence, "evidence": d.evidence, "sentiment": d.sentiment}
                        for d in fd.trend_view.diagnosis
                    ],
                    "key_risk": fd.trend_view.key_risk,
                    "key_opportunity": fd.trend_view.key_opportunity,
                    "confidence": fd.trend_view.confidence,
                }

            if fd.risk_view:
                diag["risk"] = {
                    "score": fd.risk_view.overall_score,
                    "level": fd.risk_view.risk_level,
                    "diagnosis": [
                        {"claim": d.claim, "confidence": d.confidence, "evidence": d.evidence, "sentiment": d.sentiment}
                        for d in fd.risk_view.diagnosis
                    ],
                    "key_risk": fd.risk_view.key_risk,
                    "key_opportunity": fd.risk_view.key_opportunity,
                    "confidence": fd.risk_view.confidence,
                }

            if fd.value_view:
                diag["value"] = {
                    "score": fd.value_view.overall_score,
                    "diagnosis": [
                        {"claim": d.claim, "confidence": d.confidence, "evidence": d.evidence, "sentiment": d.sentiment}
                        for d in fd.value_view.diagnosis
                    ],
                    "key_risk": fd.value_view.key_risk,
                    "key_opportunity": fd.value_view.key_opportunity,
                    "confidence": fd.value_view.confidence,
                }

            if fd.technical_view:
                diag["tech"] = {
                    "score": fd.technical_view.overall_score,
                    "diagnosis": [
                        {"claim": d.claim, "confidence": d.confidence, "evidence": d.evidence, "sentiment": d.sentiment}
                        for d in fd.technical_view.diagnosis
                    ],
                    "key_risk": fd.technical_view.key_risk,
                    "key_opportunity": fd.technical_view.key_opportunity,
                    "confidence": fd.technical_view.confidence,
                }

            if fd.debate_summary:
                ds = fd.debate_summary
                diag["debate"] = {
                    "health_score": ds.health_score,
                    "health_label": ds.health_label,
                    "consensus_level": ds.consensus_level,
                    "consensus_label": ds.consensus_label,
                    "contradictions": [
                        {"views": c.views, "issue": c.issue, "severity": c.severity, "resolution": c.resolution}
                        for c in ds.contradictions
                    ],
                    "strengths": ds.strengths,
                    "risks": ds.risks,
                    "action": ds.action,
                    "confidence": ds.confidence,
                    # v5: 多模型来源
                    "model_sources": ds.model_sources,
                    "model_reliability": ds.model_reliability,
                    "conflict_models": ds.conflict_models,
                }

            # 量化指标（前端展示用）
            qi = fd.ground_truth
            diag["quant"] = {
                "nav": qi.current_nav,
                "nav_date": qi.current_nav_date,
                "nav_history_days": qi.nav_history_days,
                "data_quality": qi.data_quality,
                "trend_strength": qi.trend.trend_strength,
                "sharpe": qi.efficiency.sharpe_ratio,
                "sortino": qi.efficiency.sortino_ratio,
                "volatility": qi.risk.annual_volatility_pct,
                "max_drawdown": qi.risk.max_drawdown_pct,
                "current_drawdown": qi.risk.current_drawdown_pct,
                "return_1m": qi.returns.return_1m_pct,
                "return_3m": qi.returns.return_3m_pct,
                "annual_return": qi.returns.annual_return_pct,
                "rsi": qi.momentum.rsi_14,
                "macd_signal": qi.macd.signal,
            }

            diag["degraded"] = fd.degraded
            per_fund_diagnosis.append(diag)

        # ---- 元数据 ----
        elapsed = time.time() - t0

        return {
            # v2 兼容字段
            "market_analysis": market_analysis,
            "holdings_health": holdings_health,
            "actions": actions,
            "portfolio_diagnosis": portfolio_diag,
            "debate_verdict": debate_verdict,
            "ground_truth": ground_truth,

            # v3 新增字段
            "per_fund_diagnosis": per_fund_diagnosis,

            # RFC-020 块3: 盘中行情方向 — 标明市场时效，不冒充精确基金净值
            "intraday_view": self._build_intraday_view(report.per_fund_diagnosis),
            # RFC-020 块5: 市场基准对比元信息
            "benchmark": {
                "name": "沪深300",
                # peer_benchmark 挂在 QuantIndicators(fd.ground_truth) 上
                "attached": any(
                    getattr(fd.ground_truth, "peer_benchmark", None) is not None
                    for fd in report.per_fund_diagnosis
                ),
            },

            # RFC-021: 组合级增量资金分配摘要
            "incremental_allocation": getattr(report, "_alloc_meta", None),

            # 元数据
            "generated_at": report.generated_at,
            "model": f"FundAnalyzer v3 ({report.model})",
            "model_chain": report.model_chain,
            "model_roles": getattr(report, 'model_roles', {}),
            "portfolio_date": datetime.now(SHANGHAI_TZ).date().isoformat(),
            "analysis_duration_seconds": round(elapsed, 1),
            "data_duration_seconds": report.data_duration_seconds,
            "llm_call_count": report.llm_call_count,
            "llm_failure_count": report.llm_failure_count,
            "llm_fallback_count": report.llm_fallback_count,
            "degradation": {
                "any": report.degradation.any_degraded if report.degradation else False,
                "impact": report.degradation.impact if report.degradation else "none",
                "steps": report.degradation.degraded_steps if report.degradation else [],
            },
            "completeness": {
                "pct": report.completeness.completeness_pct if report.completeness else 0.0,
                "data_quality": report.completeness.data_quality_label if report.completeness else "unknown",
            },
            "engine_version": "v3",
        }

    def _build_intraday_view(self, per_fund_diagnosis):
        """RFC-020 块3: 为持仓拉14:00行情方向和时效说明。
        数据源腾讯(httpx 可用), 只产 execution_advice, 核心金额由执行门禁裁剪。
        失败/无映射基金静默跳过, 绝不中断报告。
        """
        try:
            from backend.services.intraday import build_intraday_view
            codes = [fd.fund_code for fd in per_fund_diagnosis] if per_fund_diagnosis else []
            return build_intraday_view(codes)
        except Exception:  # noqa: BLE001
            return {}

    # ═══════════════════════════════════════════════════
    # v2 兼容 — 旧引擎保留
    # ═══════════════════════════════════════════════════

    def _step1_per_fund_analysis_v2(self, facts: dict) -> list[dict]:
        """v2 逐基金分析 (简化版, 不使用 LLM)"""
        holdings = facts["per_fund"]
        results = []
        for h in holdings:
            pnl = h["pnl_pct"]
            score = 70
            if pnl > 5: score = 85
            elif pnl > 0: score = 75
            elif pnl > -5: score = 55
            elif pnl > -10: score = 40
            else: score = 25
            if h["is_money_fund"]: score = 88
            results.append({
                "fund_code": h["fund_code"],
                "fund_name": h["fund_name"],
                "health_score": score,
                "health_diagnosis": f"v2 简化分析: 盈亏 {pnl:+.1f}%",
                "risk_factors": [f"盈亏 {pnl:+.1f}%"],
                "optimistic_factors": [],
                "data_citations": [],
                "key_metric": "盈亏百分比",
                "fund_type": h.get("fund_type", "未知"),
                "current_mv": h["current_mv"],
                "mv_ratio": h["mv_ratio"],
                "pnl_pct": pnl,
                "nav_change_pct": h.get("nav_change_pct"),
                "is_money_fund": h["is_money_fund"],
            })
        return results

    def _step2_synthesis_v2(self, facts: dict, fund_analyses: list[dict]) -> dict:
        """v2 组合综合诊断 (简化版)"""
        actions = []
        for fa in fund_analyses:
            if fa.get("is_money_fund"):
                action, priority = "hold", "low"
            elif fa["pnl_pct"] > 5: action, priority = "add", "medium"
            elif fa["pnl_pct"] > -5: action, priority = "hold", "medium"
            elif fa["pnl_pct"] > -15: action, priority = "watch", "medium"
            else: action, priority = "reduce", "high"
            actions.append({
                "fund_code": fa["fund_code"], "fund_name": fa["fund_name"],
                "action": action, "priority": priority,
                "reason": f"v2: 盈亏 {fa['pnl_pct']:+.1f}%",
                "expected_effect": "",
            })
        return {
            "market_analysis": {
                "trend": facts["trend"]["state"],
                "key_signals": [],
                "overall": f"v2 自动诊断 (组合盈亏 {facts['summary']['total_pnl_pct']:+.1f}%)",
            },
            "portfolio_diagnosis": {
                "concentration_risk": f"前3持仓 {facts['concentration']['top3_ratio']}%",
                "rebalance_suggestion": "",
                "overall_assessment": f"v2 简化模式",
                "strength": "",
                "weakness": "",
            },
            "actions": actions,
        }

    def _step4_assemble_v2(self, facts, fund_analyses, synthesis, debate, t0) -> dict:
        """v2 组装"""
        return {
            "market_analysis": synthesis["market_analysis"],
            "holdings_health": [
                {"fund_code": fa["fund_code"], "fund_name": fa["fund_name"],
                 "health_score": fa["health_score"], "health_diagnosis": fa["key_metric"],
                 "concerns": "; ".join(fa.get("risk_factors", [])[:3]),
                 "suggestion": next((a["action"] for a in synthesis["actions"] if a["fund_code"] == fa["fund_code"]), "hold"),
                 "data_citations": []}
                for fa in fund_analyses
            ],
            "actions": synthesis["actions"],
            "portfolio_diagnosis": synthesis["portfolio_diagnosis"],
            "debate_verdict": {"passed": True, "severity": "none", "issues": [], "arbiter": None},
            "ground_truth": {
                "total_market_value": facts["summary"]["total_market_value"],
                "total_pnl": facts["summary"]["total_pnl"],
                "total_pnl_pct": facts["summary"]["total_pnl_pct"],
                "concentration_top3": facts["concentration"]["top3_ratio"],
                "trend_state": facts["trend"]["state"],
                "trend_return": facts["trend"].get("long_return_pct", 0),
                "volatility": facts["trend"].get("volatility_pct", 0),
                "per_fund_summary": [
                    {"fund_code": f["fund_code"], "fund_name": f["fund_name"],
                     "mv_ratio": f["mv_ratio"], "pnl_pct": f["pnl_pct"],
                     "nav_change_pct": f.get("nav_change_pct")}
                    for f in facts["per_fund"]
                ],
            },
            "generated_at": datetime.now().isoformat(),
            "model": "v2-legacy",
            "model_chain": {},
            "portfolio_date": str(date.today()),
            "analysis_duration_seconds": round(time.time() - t0, 1),
            "engine_version": "v2",
        }
