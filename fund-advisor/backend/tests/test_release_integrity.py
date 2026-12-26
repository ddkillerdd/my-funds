"""虚构夹具覆盖报告扩容、数据概览和按需观察区。"""
import json
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable
from alembic.migration import MigrationContext
from alembic.operations import Operations

from backend.models.advisor_report import AdvisorReport
from backend.models.holding import FundHolding
from backend.models.fund import Fund
from backend.services import report_store
from backend.services.nav_service import NavService


# 只建三张内存表，所有数据在测试结束时释放。
@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    for entity in (AdvisorReport, Fund, FundHolding):
        entity.__table__.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


# 大于旧上限的 UTF-8 报告必须完整回读，保留新近三十份。
def test_large_report_round_trip(db):
    payload = {"model": "synthetic", "text": "观察🌱" * 12000}
    assert "MEDIUMTEXT" in str(CreateTable(AdvisorReport.__table__).compile(dialect=mysql.dialect()))
    for i in range(31):
        db.add(AdvisorReport(id=i+1, model_used="fake", report_json="{}"))
    db.commit()
    key = report_store.save_report(db, payload, None)
    assert key == 32 and db.query(AdvisorReport).count() == 30 and db.get(AdvisorReport, 2) is None
    assert json.loads(db.get(AdvisorReport, key).report_json) == payload


# 模拟驱动静默截断，必须回滚并保留先前报告。
def test_truncation_rolls_back(db, monkeypatch):
    db.add(AdvisorReport(id=1, report_json="{}", model_used="fake"))
    db.commit()
    # 模拟回读正文缺失最后一个字符。
    def truncate(row):
        row.report_json = row.report_json[:-1]
    monkeypatch.setattr(db, "refresh", truncate)
    assert report_store.save_report(db, {"text": "截断测试"}, "fake") is None
    assert db.query(AdvisorReport).count() == 1 and db.get(AdvisorReport, 1).report_json == "{}"


# 在不连接实际 MySQL 的情况下编译同一迁移，验证仅修改目标列且可安全重入。
@pytest.mark.parametrize("collation", [None, "utf8mb4_unicode_ci"])
def test_migration_sql(monkeypatch, collation):
    import importlib.util
    import io
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "alembic/versions/d8e9f0a1b2c3_expand_advisor_report.py"
    spec = importlib.util.spec_from_file_location("migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    out = io.StringIO()
    ctx = MigrationContext.configure(dialect_name="mysql", opts={"as_sql": True, "output_buffer": out})
    migration.op = Operations(ctx)
    col = {"name": "report_json", "type": mysql.TEXT(collation=collation), "nullable": False, "comment": "完整分析报告 JSON"}
    monkeypatch.setattr(migration.sa, "inspect", lambda conn: SimpleNamespace(get_columns=lambda name: [col]))
    migration.upgrade()
    col["type"] = mysql.MEDIUMTEXT()
    migration.upgrade()
    sql = out.getvalue()
    assert sql.count("ALTER TABLE") == 1
    clause = f" COLLATE {collation}" if collation else ""
    assert f"advisor_report MODIFY report_json MEDIUMTEXT{clause} NOT NULL" in sql
    col["type"] = mysql.LONGTEXT()
    with pytest.raises(RuntimeError):
        migration.upgrade()
    col.update(type=mysql.TEXT(), nullable=True)
    with pytest.raises(RuntimeError):
        migration.upgrade()
    with pytest.raises(RuntimeError):
        migration.downgrade()


# 故障日志只留长度及错误码，不带数据库实参或报告正文。
def test_mysql_code_no_body(db, monkeypatch, caplog):
    def fail():
        """模拟数据库拒绝超长正文。"""
        raise DataError("PRIVATE", {"x": "PRIVATE"}, Exception(1406, "PRIVATE"))
    monkeypatch.setattr(db, "commit", fail)
    assert report_store.save_report(db, {"text": "PRIVATE"}, "fake") is None
    assert "db_code=1406" in caplog.text and "bytes=18" in caplog.text and "PRIVATE" not in caplog.text


# 只统计去重持仓，无关基金、失效账户和缺失值不增加有效净值数。
def test_nav_scope(db):
    for i, code in enumerate(["000001", "000001", "000002", "000003"], 1):
        db.add(FundHolding(id=i, fund_code=code, fund_name="合成", platform=str(i), fund_account="x",
                           trade_account="x", shares=1, share_date=date(2026, 1, 5), status=int(i != 4)))
    for i in (1, 3, 4):
        db.add(Fund(id=i, fund_code=str(i).zfill(6), fund_name="合成", latest_nav=1,
                    latest_nav_date=date(2026, 1, 5+i)))
    db.commit()
    assert NavService(db).get_nav_status() == dict(total_funds=2, funds_with_nav=1,
                                                  funds_missing_nav=1, latest_nav_date="2026-01-06")


# 手动研究只产生费用例算，不写入持仓，限额不明时不产生任何费率试算。
def test_research_isolated(db, monkeypatch):
    from backend.api.advisor import public_purchase_options
    from backend.services import public_purchase_source, research_metrics
    rows = [dict(fund_code=code, purchase_status="limited", public_daily_limit_rmb=cap,
                 min_purchase_rmb=1, subscription_fee_rate_pct=0.12) for code, cap in
            [("007466", 10), ("007467", None)]]
    monkeypatch.setattr(public_purchase_source, "fetch_current_public_options", lambda codes: rows)
    monkeypatch.setattr(research_metrics, "get_research_metrics", lambda codes: {})
    result = public_purchase_options(db, include_research=True)
    assert all(a["payment_rmb"] == 0 and not a["is_holding"] for a in result["items"])
    assert rows[0]["fee_example"]["gross_payment_rmb"] == 10
    assert rows[0]["fee_example"]["estimated_fee_rmb"] == 0.01 and "fee_example" not in rows[1]
    assert db.query(FundHolding).count() == 0 and not result["account_verified"]


# 历史验证失败即使曾标为通过，也不能展示付款入口或非零建议。
def test_old_report_warning_keeps_original_and_blocks_display():
    from backend.api.advisor import _patch_report_actions
    saved = {"debate_verdict": {"passed": True, "v3_warnings": ["交叉验证LLM调用失败"]},
             "actions": [{"action_amount": 10, "purchase_check": {"status": "allowed"}}]}
    result = _patch_report_actions(saved)
    assert not result["debate_verdict"]["passed"]
    assert result["actions"][0]["action_amount"] == 0
    assert "purchase_check" not in result["actions"][0]
    assert saved["debate_verdict"]["passed"] and saved["actions"][0]["action_amount"] == 10
