"""把用户确认的资金与操作频率规则落实为确定性程序门禁。"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
from math import isfinite
from typing import Iterable, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend.models.trade_execution import TradeExecution
from backend.services.purchase_channel_service import SHANGHAI, floor_money, load_channel_quotes, plan_purchase
from backend.services.trading_calendar import is_trading_day, previous_trading_day


DAILY_BUY_LIMIT_RMB = 20.0
MONTHLY_BUY_LIMIT_RMB = 200.0
DECISION_TIME = "14:00"
_BUY_ACTIONS = {"buy", "add", "increase"}
_GOOD_QUALITY = {"good", "adequate", "良好", "充足"}
_PRIORITY_RANK = {"high": 3, "medium": 2, "low": 1}


def _to_finite_float(value, default: float = 0.0) -> float:
    """把可能为空或异常的金额转成有限浮点数。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if isfinite(number) else default


def _field(item, name: str, default=None):
    """同时读取 ORM 对象和测试用字典字段。"""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _fund_quality_map(report: dict) -> dict[str, dict]:
    """提取逐基金量化数据质量和长期收益字段。"""
    result = {}
    for item in report.get("per_fund_diagnosis") or []:
        if not isinstance(item, dict) or not item.get("fund_code"):
            continue
        quant = item.get("quant") or item.get("quant_indicator") or {}
        result[str(item["fund_code"])] = quant if isinstance(quant, dict) else {}
    return result


# 同时核对新版验证状态和旧版警告，防止历史报告错误的通过标记解除拦截。
def cross_validation_failed(report: dict) -> bool:
    verdict = report.get("debate_verdict", {})
    if not isinstance(verdict, dict) or verdict.get("passed") is False:
        return True
    if verdict.get("cross_validation_status", "passed") != "passed":
        return True
    # 旧版曾以 0.45 的兜底置信度判为通过，失败信息只留在警告中。
    warnings = verdict.get("v3_warnings") or []
    if isinstance(warnings, str):
        warnings = [warnings]
    return not isinstance(warnings, list) or any(
        isinstance(warning, str) and "交叉验证LLM调用失败" in warning for warning in warnings
    )


def _global_data_ready(report: dict) -> tuple[bool, list[str]]:
    """检查报告是否足以生成可执行金额，任何降级均失败关闭。"""
    reasons = []
    degradation = report.get("degradation") or {}
    completeness = report.get("completeness") or {}
    if bool(degradation.get("any")):
        reasons.append("analysis_degraded")
    if cross_validation_failed(report):
        reasons.append("cross_validation_failed")
    quality = str(completeness.get("data_quality") or "unknown").strip().lower()
    if quality not in _GOOD_QUALITY:
        reasons.append("report_data_quality_not_ready")
    return not reasons, reasons


def _strict_cooldown_exception(report: dict, action: dict, quality_map: dict[str, dict]) -> bool:
    """仅在实时超跌且长期收益为正、数据完整时放宽一次连续交易限制。"""
    code = str(action.get("fund_code") or "")
    intraday = (report.get("intraday_view") or {}).get(code) or {}
    quant = quality_map.get(code) or {}
    quality = str(quant.get("data_quality") or "unknown").strip().lower()
    annual_return = _to_finite_float(quant.get("annual_return"), default=float("-inf"))
    return bool(
        quality in _GOOD_QUALITY
        and intraday.get("decision_live") is True
        and intraday.get("realtime_ok") is True
        and intraday.get("signal") == "oversold"
        and annual_return > 0
    )


def _history_budget(executions: Iterable, today: date) -> dict:
    """按实际付款汇总跨报告的当日买入代码、日月买入额和最近买入日。"""
    daily_spent = 0.0
    monthly_spent = 0.0
    daily_buy_codes = set()
    buy_dates = []
    for row in executions:
        amount = _to_finite_float(_field(row, "actual_amount"), 0.0)
        if amount <= 0:
            continue
        raw_date = str(_field(row, "report_date", ""))
        try:
            trade_day = date.fromisoformat(raw_date)
        except ValueError:
            continue
        if trade_day == today:
            daily_spent += amount
            # 旧版纯金额汇总不含代码；逐笔反馈有代码字段时，空值也不能放行其他基金。
            if not isinstance(row, dict) or "fund_code" in row:
                daily_buy_codes.add(str(_field(row, "fund_code") or "").strip())
        if trade_day.year == today.year and trade_day.month == today.month and trade_day <= today:
            monthly_spent += amount
        if trade_day < today:
            buy_dates.append(trade_day)
    return {
        "daily_spent": round(daily_spent, 2),
        "daily_buy_codes": daily_buy_codes,
        "monthly_spent": round(monthly_spent, 2),
        "last_buy_date": max(buy_dates) if buy_dates else None,
    }


# 生成与确认时取较小资金上限，扣除今日已付款，绝不把拟卖出款算作现金。
def _remaining_cash(report, daily_spent, daily_remaining, current_capital):
    if "incremental_allocation" not in report:
        return daily_remaining
    allocation = report.get("incremental_allocation")
    if not isinstance(allocation, dict):
        return 0.0
    try:
        limit = floor_money(allocation.get("available_capital"))
        if current_capital is not None:
            limit = min(limit, floor_money(current_capital))
        return max(0.0, float(limit - floor_money(daily_spent)))
    except ValueError:
        return 0.0


def apply_execution_policy(
    report: dict,
    executions: Iterable = (),
    today: Optional[date] = None,
    daily_limit: float = DAILY_BUY_LIMIT_RMB,
    monthly_limit: float = MONTHLY_BUY_LIMIT_RMB,
    decision_time: str = DECISION_TIME,
    channel_quotes=None,
    now: Optional[datetime] = None,
    current_capital=None,
) -> dict:
    """限制报告金额：日20、月200、单日一只及相邻交易日冷却。"""
    clock = now or datetime.now(SHANGHAI)
    target_day = today or clock.astimezone(SHANGHAI).date()
    result = deepcopy(report)
    actions = result.get("actions") or []
    quality_map = _fund_quality_map(result)
    data_ready, global_reasons = _global_data_ready(result)
    budget = _history_budget(executions, target_day)
    # 自定义配置仅可收紧已约定的日、月上限。
    daily_limit = min(DAILY_BUY_LIMIT_RMB, max(0.0, _to_finite_float(daily_limit)))
    monthly_limit = min(MONTHLY_BUY_LIMIT_RMB, max(0.0, _to_finite_float(monthly_limit)))
    daily_remaining = max(0.0, float(floor_money(daily_limit) - floor_money(budget["daily_spent"])))
    monthly_remaining = max(0.0, float(floor_money(monthly_limit) - floor_money(budget["monthly_spent"])))
    cash_remaining = _remaining_cash(result, budget["daily_spent"], daily_remaining, current_capital)
    last_buy_date = budget["last_buy_date"]
    trading_today = is_trading_day(target_day)
    previous_day = previous_trading_day(target_day)
    # 只看今天以前的买入。休市期间若也有正向反馈，不能覆盖节前记录并提前解锁。
    cooldown_active = last_buy_date is not None and (
        previous_day is None or last_buy_date >= previous_day
    )

    positive_actions = []
    for action in actions:
        # 重新计算时清除旧渠道预览，不能让旧的 checked 状态覆盖本轮拦截。
        action.pop("purchase_check", None)
        raw_amount = _to_finite_float(action.get("action_amount"), 0.0)
        action["raw_action_amount"] = raw_amount
        action["policy_status"] = "unchanged"
        action["policy_reasons"] = []
        if not data_ready and raw_amount != 0:
            action["action_amount"] = 0.0
            action["policy_status"] = "blocked"
            action["policy_reasons"] = list(global_reasons)
            continue
        if raw_amount > 0 and (action.get("friction_held") or "hard_drawdown_stop" in (action.get("risk_hits") or [])):
            action.update(action_amount=0.0, policy_status="blocked", policy_reasons=["hard_risk_limit"])
        elif raw_amount > 0 and str(action.get("action") or "") in _BUY_ACTIONS:
            positive_actions.append(action)
        elif raw_amount > 0:
            action["action_amount"] = 0.0
            action["policy_status"] = "blocked"
            action["policy_reasons"] = ["buy_direction_invalid"]

    selected = None
    if data_ready and positive_actions:
        selected = max(
            positive_actions,
            key=lambda item: (
                _PRIORITY_RANK.get(str(item.get("priority") or "low"), 0),
                _to_finite_float(item.get("raw_action_amount"), 0.0),
                str(item.get("fund_code") or ""),
            ),
        )

    for action in positive_actions:
        if action is not selected:
            action["action_amount"] = 0.0
            action["policy_status"] = "blocked"
            action["policy_reasons"] = ["single_fund_daily_limit"]
            continue
        exception = (
            cooldown_active and trading_today is True and previous_day is not None
            and _strict_cooldown_exception(result, action, quality_map)
        )
        action["cooldown_exception"] = exception
        reasons = []
        # 仅同一只基金可继续使用剩余额度；出现多只记录时不再追加，也不改投备选。
        bought_today = budget["daily_buy_codes"]
        if bought_today and bought_today != {str(action.get("fund_code") or "").strip()}:
            reasons.append("single_fund_daily_limit")
        if daily_remaining <= 0:
            reasons.append("daily_buy_limit_reached")
        if monthly_remaining <= 0:
            reasons.append("monthly_buy_limit_reached")
        if cash_remaining <= 0 and daily_remaining > 0 and monthly_remaining > 0:
            reasons.append("cash_unavailable")
        if trading_today is False:
            reasons.append("non_trading_day")
        elif trading_today is None or previous_day is None:
            reasons.append("trading_calendar_unavailable")
        elif cooldown_active and not exception:
            reasons.append("consecutive_trading_day_cooldown")
        if reasons:
            action["action_amount"] = 0.0
            action["policy_status"] = "blocked"
            action["policy_reasons"] = reasons
            continue
        raw_amount = _to_finite_float(action.get("raw_action_amount"), 0.0)
        allowed = float(floor_money(min(raw_amount, daily_remaining, monthly_remaining, cash_remaining)))
        check = plan_purchase(str(action.get("fund_code") or ""), allowed, channel_quotes, clock)
        if clock.astimezone(SHANGHAI).date() != target_day:
            check.update(status="blocked", gross_payment_rmb=0.0, reasons=["quote_date_mismatch"])
        action["purchase_check"] = check
        action["action_amount"] = check["gross_payment_rmb"]
        if check["status"] != "checked":
            action["policy_status"] = "blocked"
            action["policy_reasons"] = check["reasons"]
        else:
            final_amount = action["action_amount"]
            action["policy_status"] = "allowed" if final_amount == raw_amount else "capped"
            action["policy_reasons"] = [] if final_amount == raw_amount else ["budget_or_channel_cap_applied"]

    result["execution_policy"] = {
        "decision_time": decision_time,
        "timezone": "Asia/Shanghai",
        "daily_buy_limit_rmb": daily_limit,
        "monthly_buy_limit_rmb": monthly_limit,
        "daily_buy_spent_rmb": budget["daily_spent"],
        "monthly_buy_spent_rmb": budget["monthly_spent"],
        "daily_buy_remaining_rmb": round(daily_remaining, 2),
        "monthly_buy_remaining_rmb": round(monthly_remaining, 2),
        "cash_remaining_rmb": min(cash_remaining, daily_remaining, monthly_remaining),
        "single_fund_per_day": True,
        "cooldown_active": cooldown_active,
        "previous_trading_day": previous_day.isoformat() if previous_day else None,
        "last_buy_date": last_buy_date.isoformat() if last_buy_date else None,
        "strict_exception_rule": "实时超跌+长期年化收益为正+逐基金及整报告数据完整",
        "data_quality_ready": data_ready,
        "global_gate_reasons": global_reasons,
        "actual_amount_source": "trade_execution.actual_amount",
        "holiday_guard_owner": "OpenClaw调度及后端交易日复核",
        "budget_amount_basis": "跨所有平台合计实际支付总额，包含申购费；卖出不补回买入额度",
        "purchase_channel_gate": True,
        "channel_quote_max_age_minutes": 30,
        "redemption_fee_checked": False,
    }
    return result


def apply_execution_policy_from_db(
    db: Session,
    report: dict,
    today: Optional[date] = None,
    daily_limit: float = DAILY_BUY_LIMIT_RMB,
    monthly_limit: float = MONTHLY_BUY_LIMIT_RMB,
    decision_time: str = DECISION_TIME,
    now: Optional[datetime] = None,
    confirmed_quotes: Optional[list[dict]] = None,
) -> dict:
    """读取实际操作后应用门禁；当次手动证据仅在内存覆盖渠道输入，不保存。"""
    clock = now or datetime.now(SHANGHAI)
    target_day = today or clock.astimezone(SHANGHAI).date()
    # 本月用于算额度，另取月初前最近一次正向付款日，跨长假、跨年也不截断冷却记录。
    month_start = target_day.replace(day=1).isoformat()
    prior_buy_date = (
        select(func.max(TradeExecution.report_date))
        .where(TradeExecution.report_date < month_start, TradeExecution.actual_amount > 0)
        .scalar_subquery()
    )
    rows = (
        db.query(TradeExecution)
        .filter(
            TradeExecution.actual_amount > 0,
            or_(TradeExecution.report_date >= month_start, TradeExecution.report_date == prior_buy_date),
            TradeExecution.report_date <= target_day.isoformat(),
        )
        .all()
    )
    current_capital = None
    if "incremental_allocation" in report:
        from backend.services.config_service import get_available_capital
        current_capital = get_available_capital(db) or 0.0
    return apply_execution_policy(
        report,
        rows,
        current_capital=current_capital,
        today=target_day,
        daily_limit=daily_limit,
        monthly_limit=monthly_limit,
        decision_time=decision_time,
        channel_quotes=load_channel_quotes(db) if confirmed_quotes is None else confirmed_quotes,
        now=clock,
    )


def fail_closed_execution_policy(report: dict, reason: str = "policy_unavailable") -> dict:
    """门禁计算异常时把所有非零建议金额归零，避免绕过安全规则。"""
    result = deepcopy(report)
    for action in result.get("actions") or []:
        action.pop("purchase_check", None)
        raw_amount = _to_finite_float(action.get("action_amount"), 0.0)
        action["raw_action_amount"] = raw_amount
        if raw_amount != 0:
            action["action_amount"] = 0.0
            action["policy_status"] = "blocked"
            action["policy_reasons"] = [reason]
    result["execution_policy"] = {
        "decision_time": DECISION_TIME,
        "timezone": "Asia/Shanghai",
        "daily_buy_limit_rmb": DAILY_BUY_LIMIT_RMB,
        "monthly_buy_limit_rmb": MONTHLY_BUY_LIMIT_RMB,
        "data_quality_ready": False,
        "global_gate_reasons": [reason],
        "fail_closed": True,
    }
    return result
