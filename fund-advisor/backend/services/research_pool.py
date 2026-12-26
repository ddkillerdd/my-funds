"""只读观察池。仅整理研究线索，不访问数据库、行情或交易渠道。"""
from __future__ import annotations

from collections.abc import Iterable


# 按研究方向排列，份额类别和不同管理人的同标的产品共用一个分组。
_WATCHLIST = (
    ("007466", "华泰柏瑞中证红利低波ETF联接A", "中证红利低波动", "与C类跟踪同一指数，比较持有期成本和回撤。"),
    ("007467", "华泰柏瑞中证红利低波ETF联接C", "中证红利低波动", "与A类跟踪同一指数，比较销售服务费和赎回费。"),
    ("000216", "华安黄金ETF联接A", "黄金", "与C类共享黄金敞口，关注金价波动和跟踪误差。"),
    ("000217", "华安黄金ETF联接C", "黄金", "与A类共享黄金敞口，比较不同持有期的费用。"),
    ("007170", "易方达中债1-3年国开行债券指数C", "1-3年国开债", "观察短久期政策性金融债的利率风险和净值波动。"),
    ("016453", "南方纳斯达克100指数发起(QDII)C", "纳斯达克100", "比较同标的产品的跟踪误差、费用和限购状态。"),
    ("013308", "易方达恒生科技ETF联接(QDII)A", "恒生科技", "关注港股科技行业集中度、汇率和净值时差。"),
    ("022430", "华夏中证A500ETF联接A", "中证A500", "观察A股宽基表现，比较行业分布和跟踪误差。"),
    ("018044", "天弘纳斯达克100指数(QDII)C", "纳斯达克100", "关注海外科技股集中度、汇率和限购状态。"),
    ("270042", "广发纳指100ETF联接(QDII)人民币A", "纳斯达克100", "比较同标的产品的持有期成本、汇率风险和限购状态。"),
)
RESEARCH_CODES = frozenset(code for code, *_ in _WATCHLIST)


# 排除已持有的代码，仅按明确映射标注同标的重叠，不据此推断其他持仓的相关性。
def research_watchlist(held_codes: Iterable[str]) -> list[dict]:
    held = set(held_codes)
    held_groups = {group for code, _, group, _ in _WATCHLIST if code in held}
    return [
        {
            "fund_code": code,
            "fund_name": name,
            "group": group,
            "overlap": group in held_groups,
            "note": ("与现有持仓跟踪同一标的，不增加标的种类。" if group in held_groups else "") + note,
            "payment_rmb": 0.0,
        }
        for code, name, group, note in _WATCHLIST
        if code not in held
    ]
