"""手动与定时报告共用的保存、快照、保留上限和脱敏诊断。"""
import json
import logging
from datetime import datetime, timedelta, timezone

from backend.models.advisor_report import AdvisorReport

logger = logging.getLogger(__name__)
MAX_REPORTS = 30
MAX_BYTES = 2**24 - 1
SHANGHAI = timezone(timedelta(hours=8))


# 只提取驱动的数字错误码，避免日志记录带 SQL 参数的异常正文。
def _log_error(stage, exc, size):
    args = getattr(getattr(exc, "orig", None), "args", ())
    code = args[0] if args and type(args[0]) is int else None
    logger.warning("report_store stage=%s category=%s db_code=%s bytes=%d",
                   stage, type(exc).__name__, code, size)


# 仅提取回测必需的方向和净值，诊断降级时不产生新的方向样本。
def _snapshot(db, report_id, result):
    if (result.get("degradation") or {}).get("any") or (result.get("debate_verdict") or {}).get("passed") is False:
        return
    from backend.services.backtest_service import BacktestService
    actions = [{k: a.get(k) for k in ("fund_code", "fund_name", "action", "change_pct")}
               for a in result.get("actions") or [] if a.get("fund_code") and a.get("action")]
    navs = {}
    for item in result.get("per_fund_diagnosis") or []:
        q = item.get("quant") or item.get("quant_indicator") or {}
        if item.get("fund_code") and q.get("nav") is not None:
            navs[item["fund_code"]] = q["nav"]
    BacktestService(db).record_advice(report_id=report_id, advice_date=datetime.now(SHANGHAI).date(),
                                      actions=actions, fund_navs=navs)


# 沿用原有最近三十份保留规则，同秒生成时按编号确定顺序。
def _prune(db):
    old = (db.query(AdvisorReport.id).order_by(AdvisorReport.created_at.desc(), AdvisorReport.id.desc())
           .offset(MAX_REPORTS).all())
    if old:
        db.query(AdvisorReport).filter(AdvisorReport.id.in_([r[0] for r in old])).delete(synchronize_session=False)
        db.commit()


# 主记录独立提交，后续统计或清理失败不能掩盖已提交的新编号。
def save_report(db, result, default_model):
    size = 0
    try:
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        size = len(payload.encode("utf-8"))
        if size > MAX_BYTES:
            raise OverflowError("报告超出字段容量")
        row = AdvisorReport(report_json=payload, model_used=result.get("model") or default_model)
        db.add(row)
        # 先在同一事务中回读校验，再提交，避免非严格模式截断后误报成功。
        db.flush()
        db.refresh(row)
        report_id = row.id
        if not report_id or row.report_json != payload:
            raise ValueError("报告编号或正文校验失败")
        db.commit()
    except Exception as exc:
        db.rollback()
        _log_error("persist", exc, size)
        return None
    try:
        _snapshot(db, report_id, result)
    except Exception as exc:
        db.rollback()
        _log_error("snapshot", exc, size)
    try:
        _prune(db)
    except Exception as exc:
        db.rollback()
        _log_error("retention", exc, size)
    return report_id
