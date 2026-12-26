"""定时顾问任务：生成分析结果并披露完整操作边界。

本模块可由以下入口触发：
1. OpenClaw cron（首选）——交易日邮件投递由 OpenClaw 负责；
2. 直接 API 调用——POST /api/scheduler/run-advisor。

正常路径可能持久化报告（AdvisorReport/AdviceSnapshot）、验证样本、可能更新回测统计
（FactorHitRate），也可能调用外部模型。本地 fund-advisor 邮件路径已禁用，真实 QQ/邮件
投递和去重由 OpenClaw 负责。
"""

import logging
from datetime import datetime, date
from typing import Optional

from sqlalchemy.orm import Session

from backend.services.advisor_service import AdvisorService
from backend.services.report_store import save_report
from backend.services.execution_policy import cross_validation_failed

logger = logging.getLogger(__name__)

OPERATION_SCOPE = "advisor_analysis_with_persistence_and_backtest_updates"


class AdvisorJob:
    """Run AI portfolio analysis and push results."""

    def __init__(self, db: Session, push_email: bool = False, model: Optional[str] = None, force: bool = False, persist_report: bool = True, read_only: bool = False):
        """初始化顾问任务；未指定模型时使用统一的主模型配置。"""
        from backend.config import get_settings

        self.db = db
        self.push_email = push_email
        self.model = model or get_settings().ANALYZER_PRIMARY_MODEL
        self.force = force
        self.persist_report = persist_report
        self.read_only = read_only
        self.report_id = None  # 本次运行保存的 advisor_report.id（供调用方/cron 获取）

    def _today_cst(self) -> date:
        """Return the current calendar date in Asia/Shanghai (UTC+8)."""
        from datetime import timezone, timedelta
        return datetime.now(timezone(timedelta(hours=8))).date()

    # 两个入口共用保存逻辑；本轮只有取得新编号后才进入回测。
    def _persist_report(self, result: dict) -> None:
        self.report_id = save_report(self.db, result, self.model)

    # 为分析和保存失败提供不含模型正文的统一结果。
    def _failure_result(self, start_time: datetime, stage: str) -> dict:
        """返回无报告的明确技术失败，不伪造分析、不继续回测或发送邮件。"""
        contract = {
            "operation_scope": OPERATION_SCOPE,
            "read_only": False,
            "report_persistence_enabled": bool(self.persist_report),
            "backtest_updates_enabled": False,
            "database_writes_possible": bool(self.persist_report),
            "external_model_calls_enabled": True,
            "local_email_disabled": True,
            "email_owner": "OpenClaw",
        }
        return {
            "success": False, "technical_failure": True, "is_fallback": True,
            "analysis": None, "email_sent": False, "skipped": False,
            "summary": {
                "analysis_ok": False, "report_id": None, "failure_stage": stage,
                "holding_count": 0, "actions_count": 0, "email_sent": False,
                "zero_amount": True, "started_at": start_time.isoformat(),
                "finished_at": datetime.now().isoformat(), "model": self.model,
                **contract,
            },
            **contract,
        }

    def run(self) -> dict:
        """
        执行一次有明确副作用边界的顾问分析周期。

        read_only=True 目前不支持，会在任何分析、数据库、回测或外部调用前拒绝。
        """
        if self.read_only is True:
            raise ValueError(
                "当前 run-advisor 不支持只读模式；push_email=false 仅关闭本地邮件；"
                "请使用已核实的 GET/受控只读查询"
            )
        if self.push_email or self.force:
            raise ValueError(
                "本地邮件已禁用；交易日邮件责任属于 OpenClaw，"
                "push_email 和 force 必须为 false"
            )

        start_time = datetime.now()
        # 同一个任务实例再次运行时也不能沿用旧报告编号。
        self.report_id = None
        logger.info("AdvisorJob started at {time}".format(time=start_time.isoformat()))

        # Step 1: Run AI analysis
        try:
            result = AdvisorService(self.db).analyze(model=self.model)
        except Exception as exc:
            logger.warning("advisor analysis failed: category=%s", type(exc).__name__)
            return self._failure_result(start_time, "analysis")
        if not isinstance(result, dict) or not isinstance(result.get("portfolio_diagnosis"), dict):
            return self._failure_result(start_time, "analysis_shape")
        assessment = result["portfolio_diagnosis"].get("overall_assessment")
        if not isinstance(assessment, str) or not assessment.strip():
            return self._failure_result(start_time, "analysis_shape")
        analysis_success = assessment != "无法分析"
        # 已保存和可用于决策是两件事，降级报告仍保留编号供用户查看。
        is_fallback = ("无法分析" in assessment or "暂不可用" in assessment
                       or bool((result.get("degradation") or {}).get("any"))
                       or cross_validation_failed(result))

        # Step 1.5: 持久化报告到 advisor_report（与 POST /api/advisor/analyze 行为一致，
        # 让定时任务/手动 run-advisor 的报告也能在前端回溯、计入 RFC-012 回测命中率）
        if self.persist_report:
            self._persist_report(result)
            if self.report_id is None:
                return self._failure_result(start_time, "report_persistence")

        # Step 2: RFC-012 回测验证 + 在线学习适应（每日顺带跑，10天自动收紧置信度）
        backtest = {"validated": 0, "adapted": False}
        try:
            from backend.services.backtest_service import BacktestService
            bsvc = BacktestService(self.db)
            backtest["validated"] = bsvc.validate_due()
            # 定期适应：满 10 个样本后每跑一次 refresh，可能提交命中率更新。
            adapted = bsvc.refresh_hit_rates(rolling_window=10)
            backtest["adapted"] = adapted > 0
            fb = bsvc.get_feedback()
            backtest["has_evidence"] = fb.has_evidence
            backtest["prompt_hint"] = fb.prompt_hint
        except Exception as e:  # noqa: BLE001
            logger.warning("backtest adapt failed in daily job: %s", e)
            backtest["error"] = str(e)

        # Step 3: Build summary
        backtest_updates_enabled = True
        operation_contract = {
            "operation_scope": OPERATION_SCOPE,
            "read_only": False,
            "report_persistence_enabled": bool(self.persist_report),
            "backtest_updates_enabled": backtest_updates_enabled,
            "database_writes_possible": bool(self.persist_report) or backtest_updates_enabled,
            "external_model_calls_enabled": True,
            "local_email_disabled": True,
            "email_owner": "OpenClaw",
        }
        summary = {
            "analysis_ok": analysis_success and not is_fallback,
            "holding_count": len(result.get("holdings_health", [])),
            "actions_count": len(result.get("actions", [])),
            "email_sent": False,
            "email_owner": "OpenClaw",
            "local_email_disabled": True,
            "skipped": False,
            "started_at": start_time.isoformat(),
            "finished_at": datetime.now().isoformat(),
            "model": self.model,
            "report_id": self.report_id,
            "backtest": backtest,
            **operation_contract,
        }

        return {
            "success": analysis_success,
            "is_fallback": is_fallback,
            "analysis": result,
            "email_sent": False,
            "email_owner": "OpenClaw",
            "local_email_disabled": True,
            "skipped": False,
            "summary": summary,
            **operation_contract,
        }
