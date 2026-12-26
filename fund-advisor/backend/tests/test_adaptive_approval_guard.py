"""用合成回测和隔离内存库核对保存、展示及采纳，禁止改动真实策略。"""
from datetime import date, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from backend.services.adaptive_service import AdaptiveProposal, AdaptiveService, StrategyOverride
from engine import adaptive_optimizer as opt
from engine.models import NavPoint


# 内存 SQLite 不会为 BigInteger 自动编号，使用仅测试时的本地监听器补全编号。
@pytest.fixture
def service():
    engine = create_engine("sqlite:///:memory:")
    for model in (AdaptiveProposal, StrategyOverride):
        model.__table__.create(engine)
    with Session(engine) as db:
        # 每个用例只会插入一份推荐与一个类别的配置。
        @event.listens_for(db, "before_flush")
        def assign_test_keys(session, *_):
            for row in session.new:
                row.id = 1

        yield AdaptiveService(db)
    engine.dispose()


# 经真实优化和持久化路径构造可复核的候选。
def _save_candidate(service, monkeypatch, gain=2.5, default=1):
    navs = [NavPoint((date(2024, 1, 1) + timedelta(days=i)).isoformat(), 1 + i / 1000) for i in range(500)]
    metrics = {"sharpe": 1, "max_drawdown": .12, "excess_pct": gain}
    results = [metrics, metrics, dict(metrics, excess_pct=default)]
    monkeypatch.setattr(opt, "_run_backtest", Mock(side_effect=results))
    proposal = opt.optimize_fund_class([{"code": "TEST", "nav_history": navs}], risk_class="medium",
                                       tv_grid=[.18], fr_grid=[7])
    service._persist_proposal(proposal, "medium")
    return service.db.get(AdaptiveProposal, 1)


# 旧通过标记、残缺指标、超标回撤和精度消失均不能授权；只读列表不修改历史。
@pytest.mark.parametrize("field,value", [
    ("notes", "旧版通过"), ("notes", "WFA2 保守默认样本外超额(%)=NaN"),
    ("avg_test_excess_pct", 0), ("avg_test_excess_pct", 1), ("best_max_drawdown", .16),
    ("target_vol", .9), ("best_wfe", None), ("test_days", 0), ("train_days", 249),
])
def test_old_or_incomplete_proposal_is_read_only(service, monkeypatch, field, value):
    row = _save_candidate(service, monkeypatch)
    setattr(row, field, value)
    service.db.commit()
    item = service.list_proposals()[0]
    assert not item["can_approve"] and not item["passed"] and item["reasons"]
    assert row.passed == 1
    with pytest.raises(ValueError):
        service.approve(row.id)
    assert not service.active_overrides() and row.status == "pending"


# 拒绝落库精度下失去比较优势的结果。
def test_no_approval_if_rounded_gain_disappears(service, monkeypatch):
    row = _save_candidate(service, monkeypatch, gain=1.000001)
    assert not row.passed
    assert not service.list_proposals()[0]["can_approve"]


# 已采纳与已否决都是终态，不允许重复处理或覆盖现有配置。
@pytest.mark.parametrize("method", ["approve", "reject"])
def test_applies_only_once(service, monkeypatch, method):
    _save_candidate(service, monkeypatch)
    assert service.list_proposals()[0]["can_approve"]
    assert not service.active_overrides()
    getattr(service, method)(1)
    assert not service.list_proposals()[0]["can_approve"]
    for operation in (service.approve, service.reject):
        with pytest.raises(ValueError):
            operation(1)
    assert bool(service.active_overrides()) == (method == "approve")
