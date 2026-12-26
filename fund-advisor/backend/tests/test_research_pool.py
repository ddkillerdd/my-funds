"""研究池、候选解析和公开渠道的合成测试，不访问数据库或网络。"""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from unittest.mock import Mock

import pytest
from sqlalchemy.dialects.mysql import dialect

from backend.models.fund_candidate import FundCandidate
from backend.services import public_purchase_source as source
from backend.services.fund_pool import FundPoolService, _PRESET_CANDIDATES, _parse_rank
from backend.services.purchase_channel_service import plan_purchase
from backend.services.research_pool import RESEARCH_CODES, research_watchlist


# 用虚构申购条件测试公开字段，不模拟任何真实账户。
def _page(code, state="开放申购"):
    return f"""<h4>合成基金（{code}）</h4>
    <table><tr><td>申购状态</td><td>{state}</td></tr>
    <tr><td>申购起点</td><td>1.00元</td><td>日累计申购限额</td><td>1,500.00元</td></tr></table>
    <h4>申购费率</h4><table><tr><td>---</td><td>0.00%</td></tr></table>"""


# 核对原持仓的确认权限和扩展后的只读范围。
def test_watchlist_excludes_held_and_marks_same_underlying():
    originals = {"013308", "022430", "018044", "270042"}
    additions = {"007466", "007467", "000216", "000217", "007170", "016453"}
    assert source.SUPPORTED_CODES == originals
    assert RESEARCH_CODES == originals | additions
    rows = research_watchlist([*originals, "018044", "999999"])
    assert {row["fund_code"] for row in rows} == additions
    assert [row["fund_code"] for row in rows if row["overlap"]] == ["016453"]
    assert all(row["payment_rmb"] == 0 and row["note"] and row["group"] for row in rows)
    assert research_watchlist(RESEARCH_CODES) == []


# 同标的不同份额不能当成新增方向，调用者修改结果也不会影响下一次。
def test_share_class_overlap_and_independent_results():
    rows = research_watchlist(iter(["007466", "000217"]))
    assert {row["fund_code"] for row in rows if row["overlap"]} == {"007467", "000216"}
    rows[0]["payment_rmb"] = 20
    assert all(row["payment_rmb"] == 0 and not row["overlap"] for row in research_watchlist([]))


# 排行数据中的数值或历史默认标记都不能当成已核实开放。
def test_rank_and_legacy_candidate_never_default_to_open():
    text = "datas:" + json.dumps([",".join(["000001", "合成基金"] + ["1"] * 16)])
    assert _parse_rank(text)[0]["open_apply"] is None
    assert FundCandidate.open_apply.default is None
    pool = FundPoolService(None)
    for value, expected in ((1, None), (0, False), (None, None)):
        candidate = FundCandidate(fund_code="000001", fund_name="合成基金", open_apply=value)
        assert pool._to_dict(candidate)["open_apply"] is expected
    assert ("018044", "天弘纳斯达克100指数(QDII)C", "QDII") in _PRESET_CANDIDATES


# 只编译语句，检验预置候选刷新时会同步清除旧的开放标记。
def test_upsert_clears_old_default_on_duplicate_code():
    session = Mock()
    FundCandidate.upsert(session, "000001", "合成基金")
    compiled = session.execute.call_args.args[0].compile(dialect=dialect())
    assert compiled.params["open_apply"] is None
    before_status, separator, _ = str(compiled).partition("open_apply = %s")
    assert separator and "ON DUPLICATE KEY UPDATE" in before_status
    status_parameter = compiled.positiontup[before_status.count("%s")]
    assert compiled.params[status_parameter] is None


# 限额、未知或零费率都不代表账户可申购，冲突字段也必须保守处理。
@pytest.mark.parametrize("state, expected", [
    ("限大额", "limited"), ("限大额申购", "limited"), ("限制大额", "limited"),
    ("限制大额申购", "limited"), ("暂停大额申购", "limited"), ("暂停申购", "paused"),
    ("开放申购", "open"), ("未知", "unknown"), ("暂不开放申购", "unknown"),
])
def test_public_states_are_not_account_confirmation(state, expected):
    row = source.parse_public_purchase_page("007170", _page("007170", state))
    assert row["purchase_status"] == expected
    assert row["public_daily_limit_rmb"] == 1500
    assert row["subscription_fee_rate_pct"] == 0
    assert row["account_eligible"] is None and row["daily_remaining_rmb"] is None
    assert row["payment_rmb"] == 0 and row["is_trade_instruction"] is False
    assert plan_purchase("007170", 20, [row])["status"] == "blocked"


# 混入其他产品身份、格式异常和冲突字段都不能得到确定的结论。
def test_conflicting_or_malformed_fields_stay_unknown():
    page = _page("007170")
    mixed = source.parse_public_purchase_page("007170", page + _page("007467"))
    assert mixed["error_kind"] == "fund_identity_unverified"
    conflict = source.parse_public_purchase_page("007170", page + _page("007170", "限大额"))
    assert conflict["purchase_status"] == "unknown"
    malformed = source.parse_public_purchase_page("007170", page.replace("1,500", "1,50"))
    assert malformed["public_daily_limit_rmb"] is None


# 畸形页面不能阻塞其他代码，也不能在重复查询时引发缓存任务异常。
def test_malformed_page_isolated_from_other_codes(monkeypatch):
    # 模拟一个未闭合的单元格，其余返回完整合成页面。
    def reader(code):
        return "<tr><td>异常</tr></td>" if code == "007466" else _page(code)

    monkeypatch.setattr(source, "_CACHE", {})
    monkeypatch.setattr(source, "_fetch_page", reader)
    for _ in range(2):
        rows = source.fetch_current_public_options(["007466", "007467"])
        assert [row["purchase_status"] for row in rows] == ["unknown", "open"]
        assert rows[0]["error_kind"] == "public_source_unavailable"


# 重复、非法、非字符串、非白名单输入都不得导致额外查询。
def test_only_requested_allowed_codes_are_queried():
    calls = []

    # 记录实际传递给公开适配器的合成查询。
    def reader(code):
        calls.append(code)
        return _page(code)

    codes = ["007466", "007466", "999999", "https://example.invalid", "../007467", None, []]
    rows = source.fetch_current_public_options(codes, fetch_page=reader)
    assert calls == ["007466"]
    assert [r["fund_code"] for r in rows] == calls
    with pytest.raises(ValueError):
        source._fetch_page("999999")


# 按单一代码缓存副本，过期后的失败不能拿旧页面继续报告开放。
def test_cache_freshness_and_negative_cache(monkeypatch):
    clock = [0.0]
    calls = []

    # 第二次开始模拟上游超时。
    def reader(code):
        calls.append(code)
        if len(calls) > 1:
            raise TimeoutError("不可展示的测试错误")
        return _page(code)

    monkeypatch.setattr(source, "_CACHE", {})
    monkeypatch.setattr(source, "_fetch_page", reader)
    monkeypatch.setattr(source, "monotonic", lambda: clock[0])
    code = "000216"
    source.fetch_current_public_options([code])[0]["account_eligible"] = True
    cached = source.fetch_current_public_options([code])[0]
    assert cached["account_eligible"] is None and calls == [code]
    clock[0] += source._CACHE_SECONDS
    failed = source.fetch_current_public_options([code])[0]
    assert failed["purchase_status"] == "unknown" and "测试错误" not in str(failed)
    assert source.fetch_current_public_options([code]) == [failed] and calls == [code, code]
    clock[0] += source._ERROR_CACHE_SECONDS
    source.fetch_current_public_options([code])
    assert calls == [code, code, code]


# 同一代码并发查询只占一个后台任务，调用方超时立即得到未知。
def test_shared_inflight_lookup_and_batch_deadline(monkeypatch):
    started, release = Event(), Event()
    calls = []

    # 受事件控制的响应不会访问任何真实站点。
    def reader(code):
        calls.append(code)
        started.set()
        assert release.wait(3)
        return _page(code)

    monkeypatch.setattr(source, "_CACHE", {})
    monkeypatch.setattr(source, "_fetch_page", reader)
    monkeypatch.setattr(source, "_BATCH_SECONDS", 0.15)
    code = "007467"
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(source.fetch_current_public_options, [code])
        try:
            assert started.wait(2)
            second = source.fetch_current_public_options([code])
            assert second[0]["purchase_status"] == "unknown"
            assert first.result(timeout=1)[0]["purchase_status"] == "unknown"
        finally:
            release.set()
    assert source.fetch_current_public_options([code])[0]["purchase_status"] == "open"
    assert calls == [code]
