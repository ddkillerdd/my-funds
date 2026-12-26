"""Backtest & adaptive-learning integration layer (RFC-012).

Bridges the pure engine logic (engine/backtest.py, engine/learning.py) with the
DB, cron and report hooks:

  - record_advice(report)   : called after a report is generated -> write snapshots
  - validate_due()          : daily job -> validate pending snapshots past T+N days
  - refresh_hit_rates()     : recent-N validated samples -> recompute hit rates
  - get_stats()             : report/API -> aggregate hit rates
  - get_feedback()          : next analysis -> confidence/view calibration hints
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from backend.engine_bridge import ensure_engine_path

# 确保可以 import engine (fund-analyzer) 纯逻辑模块
ensure_engine_path()

from engine.action_mapping import normalize_action_name
from backend.models.advice_snapshot import AdviceSnapshot
from backend.models.factor_hit_rate import FactorHitRate
from backend.models.nav_history import FundNavHistory
from backend.schemas.backtest import (
    AdviceRecord,
    FactorHitRateOut,
    BacktestStats,
    FeedbackPayload,
)

logger = logging.getLogger(__name__)

# 建议日净值必须精确匹配，终点允许节假日或跨市场休市导致的有限顺延。
VALIDATE_AFTER_DAYS = 20
MAX_ALIGNMENT_DELAY_DAYS = 10
MAX_LOOKBACK_DAYS = 90
MAX_BATCH_SIZE = 256
BENCHMARK_NAME = "沪深300"
SHANGHAI = timezone(timedelta(hours=8))


# 只采纳收盘已确定的历史日线，避免使用当日盘中价或仍处于十二小时缓存期的前日盘中价。
def _last_completed_day() -> date:
    now = datetime.now(SHANGHAI)
    return now.date() - timedelta(days=2 if now.hour < 3 else 1)


# 拒绝缺失、布尔、非有限或非正的净值和指数点位。
def _positive_value(value) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


# 仅保留限定时间内的有效交易日，兼容行情接口和本地缓存返回的日期字符串。
def _benchmark_dates(series: dict, first_day: date, last_day: date) -> dict[date, Decimal]:
    closes = {}
    for raw_day, raw_value in series.items():
        try:
            day = date.fromisoformat(raw_day)
        except (TypeError, ValueError):
            continue
        value = _positive_value(raw_value)
        if first_day <= day <= last_day and day.weekday() < 5 and value is not None:
            closes[day] = value
    return closes


class BacktestService:
    def __init__(self, db: Session):
        self.db = db

    # ---------------- record ----------------

    def record_advice(
        self,
        report_id: int | None,
        advice_date: date,
        actions: list[dict],
        fund_navs: dict[str, Decimal],
        benchmark_at: Decimal | None = None,
        benchmark_name: str = BENCHMARK_NAME,
    ) -> int:
        """Write advice snapshots from a report's actions (RFC-012 §6).

        Args:
            report_id: advisor_report.id
            advice_date: the report's portfolio_date
            actions: list of {fund_code, fund_name, action, change_pct}
            fund_navs: {fund_code: nav at advice time}
            benchmark_at: benchmark index level at advice date (optional)
        """
        count = 0
        for a in actions or []:
            code = (a.get("fund_code") or "").strip()
            action = normalize_action_name(a.get("action"))
            if not code or not action:
                continue
            row = AdviceSnapshot(
                report_id=report_id,
                fund_code=code,
                fund_name=a.get("fund_name"),
                action=action,
                advice_date=advice_date,
                nav_at_advice=fund_navs.get(code),
                change_pct=a.get("change_pct"),
                benchmark_name=benchmark_name,
                benchmark_at_advice=benchmark_at,
                status="pending",
            )
            self.db.add(row)
            count += 1
        if count:
            self.db.commit()
            logger.info("record_advice: wrote %d advices for report %s", count, report_id)
        return count

    # ---------------- validate ----------------

    # 按固定建议日和首个共同到期日验证；缺少任一端数据时留待重试。
    def validate_due(self) -> int:
        from engine.backtest import validate_advice

        completed = _last_completed_day()
        earliest = completed - timedelta(days=MAX_LOOKBACK_DAYS)
        due_date = completed - timedelta(days=VALIDATE_AFTER_DAYS)
        # 一次批量取建议日的正式净值。旧记录、缺起点及未到期记录不触发行情补拉。
        pending = self.db.execute(
            select(AdviceSnapshot, FundNavHistory.unit_nav)
            .join(FundNavHistory, (FundNavHistory.fund_code == AdviceSnapshot.fund_code)
                  & (FundNavHistory.nav_date == AdviceSnapshot.advice_date))
            .where(
                AdviceSnapshot.status == "pending",
                AdviceSnapshot.advice_date.between(earliest, due_date),
                FundNavHistory.unit_nav > 0,
            )
            .order_by(AdviceSnapshot.advice_date.desc(), AdviceSnapshot.id.desc())
            .limit(MAX_BATCH_SIZE)
        ).all()
        if not pending:
            return 0

        closes = _benchmark_dates(self._fetch_benchmark_series(), earliest, completed)
        eligible = [(row, nav) for row, nav in pending if row.advice_date in closes]
        if not eligible:
            return 0

        # 仅查询本批涉及的基金和终点候选日期，避免逐行查询或引入额外外部数据源。
        target_days = sorted({
            row.advice_date + timedelta(days=VALIDATE_AFTER_DAYS + delay)
            for row, _ in eligible for delay in range(MAX_ALIGNMENT_DELAY_DAYS + 1)
        }.intersection(closes))
        if not target_days:
            return 0
        history = self.db.execute(
            select(FundNavHistory.fund_code, FundNavHistory.nav_date, FundNavHistory.unit_nav)
            .where(
                FundNavHistory.fund_code.in_({row.fund_code for row, _ in eligible}),
                FundNavHistory.nav_date.in_(target_days),
                FundNavHistory.unit_nav > 0,
            )
        )
        navs = {(code, day): _positive_value(value) for code, day, value in history}

        validated = 0
        for row, start_value in eligible:
            nav_before = _positive_value(start_value)
            due = row.advice_date + timedelta(days=VALIDATE_AFTER_DAYS)
            deadline = due + timedelta(days=MAX_ALIGNMENT_DELAY_DAYS)
            end_day = next((
                day for day in target_days
                if due <= day <= deadline and navs.get((row.fund_code, day)) is not None
            ), None)
            if nav_before is None or end_day is None:
                continue
            nav_after = navs[(row.fund_code, end_day)]
            bench_before, bench_after = closes[row.advice_date], closes[end_day]
            v = validate_advice(row.action, nav_before, nav_after, bench_before, bench_after)
            row.status = "validated"
            row.validation_date = end_day
            row.nav_at_advice = nav_before
            row.nav_at_validation = nav_after
            row.benchmark_name = BENCHMARK_NAME
            row.benchmark_at_advice = bench_before
            row.benchmark_at_validation = bench_after
            row.fund_change_pct = v.fund_change_pct
            row.benchmark_change_pct = v.benchmark_change_pct
            row.relative_return = v.relative_return
            row.verdict = v.verdict
            validated += 1

        if validated:
            self.db.commit()
        logger.info("validate_due: validated %d advices", validated)
        return validated

    # 只调用现有统一指数数据源一次，保留缓存，失败时不使用零收益替代。
    @staticmethod
    def _fetch_benchmark_series() -> dict[str, float]:
        try:
            import asyncio
            import httpx
            from engine.market_data import fetch_index_nav

            # 在同步顾问任务的独立事件循环中复用现有异步行情接口。
            async def _run():
                async with httpx.AsyncClient(timeout=15) as client:
                    pts = await fetch_index_nav(client, BENCHMARK_NAME, limit=MAX_LOOKBACK_DAYS + 1, use_cache=True)
                return pts or []

            # 同线程已有事件循环时不嵌套运行，也不创建无法等待的协程。
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                logger.warning("回测基准需由同步任务读取，本轮维持待验")
                return {}
            pts = asyncio.run(_run())
            return {d: c for d, c in pts}
        except Exception as e:  # noqa: BLE001
            logger.warning("读取回测基准失败，类型=%s", type(e).__name__)
            return {}

    # 统一从数据库排除缺任一端基准的旧记录，只取统计需要的四列。
    def _eligible_rows(self):
        return self.db.execute(
            select(AdviceSnapshot.action, AdviceSnapshot.verdict, AdviceSnapshot.advice_date, AdviceSnapshot.id)
            .where(
                AdviceSnapshot.status == "validated",
                AdviceSnapshot.benchmark_at_advice > 0,
                AdviceSnapshot.benchmark_at_validation > 0,
            )
        ).all()

    # 写入滚动统计与只读反馈共用相同的日期顺序和动作归一化规则。
    @staticmethod
    def _buckets(rows):
        buckets = {}
        for row in sorted(rows, key=lambda item: (item.advice_date, item.id), reverse=True):
            key = (normalize_action_name(row.action), "action")
            buckets.setdefault(key, []).append(row)
            buckets.setdefault(("all", "overall"), []).append(row)
        return buckets

    # 只借用缓存中的窗口长度，避免历史命中率在下次刷新前污染提示与前端统计。
    def _clean_factor_rates(self, eligible_rows=None) -> list[FactorHitRateOut]:
        from engine.backtest import summarize

        factors = self.db.execute(
            select(FactorHitRate).order_by(FactorHitRate.factor_key)
        ).scalars().all()
        if not factors:
            return []
        buckets = self._buckets(self._eligible_rows() if eligible_rows is None else eligible_rows)
        results = []
        for factor in factors:
            rows = buckets.get((factor.factor_key, factor.action_type))
            if not rows or not factor.rolling_window or factor.rolling_window <= 0:
                continue
            counts = summarize(rows[:factor.rolling_window])
            results.append(FactorHitRateOut(
                factor_key=factor.factor_key, action_type=factor.action_type,
                rolling_window=factor.rolling_window, total=counts["directional"],
                hits=counts["hits"], miss=counts["miss"], hit_rate=counts["hit_rate"],
            ))
        return results

    # 在每个有效动作桶内重算滚动命中率。
    def refresh_hit_rates(self, rolling_window: int = 20) -> int:
        """按每个统计桶最近 N 条已验证建议重新计算命中率（RFC-012 §6）。

        factor_key is derived per-row; since a snapshot may carry a hint, we bucket
        by action type and by a simple factor label emitted at record time. For now
        we key by action type.
        """
        # 在任何数据库操作前校验滚动窗口，避免无效参数产生副作用。
        if (
            isinstance(rolling_window, bool)
            or not isinstance(rolling_window, int)
            or rolling_window <= 0
        ):
            raise ValueError("rolling_window must be a positive integer")

        from engine.backtest import summarize

        buckets = self._buckets(self._eligible_rows())
        updated = 0
        for (factor_key, action_type), bucket_rows in buckets.items():
            s = summarize(bucket_rows[:rolling_window])
            hr = s["hit_rate"]
            row = self.db.execute(
                select(FactorHitRate).where(
                    FactorHitRate.factor_key == factor_key,
                    FactorHitRate.action_type == action_type,
                )
            ).scalar_one_or_none()
            if row is None:
                row = FactorHitRate(factor_key=factor_key, action_type=action_type)
                self.db.add(row)
            row.total = s["directional"]
            row.hits = s["hits"]
            row.miss = s["miss"]
            row.hit_rate = hr
            row.rolling_window = rolling_window
            updated += 1

        self.db.commit()
        logger.info("refresh_hit_rates: updated %d buckets", updated)
        return updated

    # ---------------- feedback ----------------

    # 只反馈有方向结论且基准可核验的样本。
    def get_feedback(self) -> FeedbackPayload:
        """Return calibrated confidence / action hit-rates for the next analysis (RFC-012 §7).

        NOTE: factor_key in factor_hit_rate currently buckets by action_type
        (reduce/increase) and an 'overall' pseudo-key — NOT by analytic view
        (trend/risk/value/tech). So the feedback we render is action-level hit rates;
        per-view emphasis stays empty until real per-view judgment data is attached.
        """
        action_hit_rates = {
            rate.factor_key: float(rate.hit_rate)
            for rate in self._clean_factor_rates()
            if rate.action_type == "action" and rate.hit_rate is not None
        }

        from engine.learning import build_feedback_prompt

        # No per-view data yet -> empty view_feedback, only action-level hint.
        view_feedback: dict = {}
        hint = build_feedback_prompt(view_feedback, action_hit_rates)
        return FeedbackPayload(
            view_feedback=view_feedback,
            action_hit_rates=action_hit_rates,
            prompt_hint=hint,
            has_evidence=bool(action_hit_rates),
        )

    # ---------------- stats ----------------

    # 单列缺基准的历史样本，不改写原记录，也不把它们并入命中率或覆盖率。
    def get_stats(self, limit: int = 20) -> BacktestStats:
        total = self.db.execute(select(func.count()).select_from(AdviceSnapshot)).scalar() or 0
        pending = self.db.execute(
            select(func.count()).select_from(AdviceSnapshot).where(AdviceSnapshot.status == "pending")
        ).scalar() or 0
        validated_rows = self._eligible_rows()
        excluded = 0
        if total > pending + len(validated_rows):
            # 仅在存在额外记录时区分已过期样本与缺基准的旧验证记录。
            all_validated = self.db.execute(
                select(func.count()).select_from(AdviceSnapshot).where(AdviceSnapshot.status == "validated")
            ).scalar() or 0
            excluded = max(0, all_validated - len(validated_rows))

        hits = sum(1 for r in validated_rows if r.verdict == "hit")
        miss = sum(1 for r in validated_rows if r.verdict == "miss")
        neutral = sum(1 for r in validated_rows if r.verdict == "neutral")
        directional = hits + miss
        hit_rate = Decimal(round(hits / directional, 4)) if directional else None

        by_action: dict[str, dict] = {}
        for r in validated_rows:
            action = normalize_action_name(r.action)
            d = by_action.setdefault(action, {"total": 0, "hits": 0, "miss": 0})
            d["total"] += 1
            if r.verdict == "hit":
                d["hits"] += 1
            elif r.verdict == "miss":
                d["miss"] += 1
        for d in by_action.values():
            d["directional"] = d["hits"] + d["miss"]
            d["neutral"] = d["total"] - d["directional"]
            d["coverage"] = round(d["directional"] / d["total"], 4) if d["total"] else None
            d["hit_rate"] = (
                round(d["hits"] / d["directional"], 4)
                if d["directional"] else None
            )

        factor_rates = self._clean_factor_rates(validated_rows)

        recent = self.db.execute(
            select(AdviceSnapshot).order_by(AdviceSnapshot.id.desc()).limit(limit)
        ).scalars().all()
        recent_records = []
        for row in recent:
            record = AdviceRecord.model_validate(row)
            if row.status == "validated" and (
                _positive_value(row.benchmark_at_advice) is None
                or _positive_value(row.benchmark_at_validation) is None
            ):
                record.excluded_missing_benchmark = True
                record.verdict = record.relative_return = record.benchmark_change_pct = None
            recent_records.append(record)

        return BacktestStats(
            total_advice=total,
            pending=pending,
            validated=len(validated_rows),
            excluded_missing_benchmark=excluded,
            benchmark_name=BENCHMARK_NAME,
            directional=directional,
            hits=hits,
            miss=miss,
            neutral=neutral,
            hit_rate=hit_rate,
            coverage=round(directional / len(validated_rows), 4) if validated_rows else 0.0,
            by_action=by_action,
            factor_rates=factor_rates,
            recent_advice=recent_records,
        )
