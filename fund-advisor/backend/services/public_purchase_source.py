"""按需查询白名单内的公开销售页面，始终与账户资格、剩余额度和下单隔离。"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import datetime
from html.parser import HTMLParser
import re
from threading import Lock
from time import monotonic

import httpx

from backend.services.purchase_channel_service import SHANGHAI, decimal_value
from backend.services.research_pool import RESEARCH_CODES


# 此集合也用于手动确认预览，不因扩大公开观察范围而扩大确认权限。
SUPPORTED_CODES = frozenset({"013308", "022430", "270042", "018044"})
PUBLIC_URL = "https://fundf10.eastmoney.com/jjfl_{code}.html"
MAX_BYTES = 500000
_CACHE_SECONDS = 900
_ERROR_CACHE_SECONDS = 60
_BATCH_SECONDS = 8.0
_PAGE_SECONDS = 3.0
# 进程内共用最多三个线程，每个代码只保留一个进行中的任务或短期结果。
_WORKERS = ThreadPoolExecutor(max_workers=3, thread_name_prefix="public-options")
_LOCK = Lock()
_CACHE: dict[str, tuple[float, Future]] = {}


class _TableReader(HTMLParser):
    """按节标题提取可见表格单元格，排除划掉的原费率和脚本内容。"""

    def __init__(self):
        """初始化纯内存解析状态。"""
        super().__init__(convert_charrefs=True)
        self.section = ""
        self.heading = None
        self.cell = None
        self.row = None
        self.hidden = 0
        self.rows = []
        self.headings = []

    def handle_starttag(self, tag, attrs):
        """开始收集标题或表格单元格，并跳过删除线和脚本。"""
        if tag in {"script", "style", "s", "strike", "del"}:
            self.hidden += 1
        if tag in {"h1", "h2", "h3", "h4"}:
            self.heading = []
        if tag == "tr":
            self.row = []
        if tag in {"td", "th"} and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        """仅累积可见文字，不解释页面脚本或文档中的指令。"""
        if not self.hidden:
            if self.heading is not None:
                self.heading.append(data)
            if self.cell is not None:
                self.cell.append(data)

    def handle_endtag(self, tag):
        """将完整标题和行写入解析结果。"""
        if tag in {"script", "style", "s", "strike", "del"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"h1", "h2", "h3", "h4"} and self.heading is not None:
            self.section = "".join(self.heading).strip()
            self.headings.append(self.section)
            self.heading = None
        if tag in {"td", "th"} and self.cell is not None:
            self.row.append(re.sub(r"\s+", "", "".join(self.cell)))
            self.cell = None
        if tag == "tr" and self.row is not None:
            if self.cell is not None:
                raise ValueError("公开页面的表格单元格未闭合")
            self.rows.append((self.section, self.row))
            self.row = None


def _single_field(rows, label):
    """只接受一致的字段值，页面出现互相冲突的值则返回未知。"""
    values = {cells[i + 1] for _, cells in rows for i, cell in enumerate(cells[:-1]) if cell == label}
    return values.pop() if len(values) == 1 else None


# 仅以规范的千分符分组和明确单位解释金额。
def _money_text(text):
    """仅识别明确的人民币金额，未知和无限额不转换成虚构账户额度。"""
    match = re.fullmatch(r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)(万)?元", text or "")
    if not match:
        return None
    value = decimal_value(match.group(1).replace(",", ""))
    return float(value * (10000 if match.group(2) else 1))


# 纯解析函数也支持合成页面，无网络行为。
def parse_public_purchase_page(code, markup, *, now=None):
    """提取小额申购公开费率；不生成可执行金额、不推断私有优惠。"""
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("基金代码必须为六位数字")
    clock = now or datetime.now(SHANGHAI)
    result = {
        "fund_code": code, "platform": "天天基金", "source": PUBLIC_URL.format(code=code),
        "observed_at": clock.isoformat(), "evidence_scope": "public_only",
        "account_eligible": None, "daily_remaining_rmb": None,
        "purchase_status": "unknown", "subscription_fee_rate_pct": None,
        "min_purchase_rmb": None, "public_daily_limit_rmb": None,
        "source_freshness": "页面抓取时间不等于账户状态或公告生效时间",
        "is_trade_instruction": False, "payment_rmb": 0.0,
    }
    reader = _TableReader()
    reader.feed(markup)
    identities = {item for heading in reader.headings for item in re.findall(r"[（(]([0-9]{6})[）)]", heading)}
    if identities != {code}:
        result["error_kind"] = "fund_identity_unverified"
        return result
    state = _single_field(reader.rows, "申购状态")
    result["purchase_status"] = {
        "开放申购": "open", "暂停申购": "paused",
        "限大额": "limited", "限制大额": "limited", "限大额申购": "limited",
        "限制大额申购": "limited", "暂停大额申购": "limited",
    }.get(state, "unknown")
    result["min_purchase_rmb"] = _money_text(_single_field(reader.rows, "申购起点"))
    result["public_daily_limit_rmb"] = _money_text(_single_field(reader.rows, "日累计申购限额"))
    rates = set()
    for section, cells in reader.rows:
        if section != "申购费率" or len(cells) < 2:
            continue
        tier = cells[0]
        small = re.fullmatch(r"小于([0-9]+(?:\.[0-9]+)?)(万)?元", tier)
        applies = tier in {"---", "--", "—"}
        if small:
            applies = decimal_value(small.group(1)) * (10000 if small.group(2) else 1) > 20
        # 部分页面把划线原价和优惠价放在同一格，划线移除后仍有分隔竖线。
        # 只允许两端分隔符，两个可见费率同时存在时继续返回未知。
        rate = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)%", cells[-1].strip("|"))
        if applies and rate and decimal_value(rate.group(1)) <= 100:
            rates.add(float(decimal_value(rate.group(1))))
    if len(rates) == 1:
        result["subscription_fee_rate_pct"] = rates.pop()
    if result["purchase_status"] == "unknown" or result["subscription_fee_rate_pct"] is None or result["min_purchase_rmb"] is None:
        result["error_kind"] = "public_fields_incomplete"
    return result


# 仅对固定代码拼接地址，拦截直接调用该函数的任意地址和重定向。
def _fetch_page(code):
    """固定HTTPS域名单次GET，无凭据、无重定向、无重试且限制响应大小。"""
    if code not in RESEARCH_CODES:
        raise ValueError("代码不在公开查询范围")
    deadline = monotonic() + _PAGE_SECONDS
    with httpx.Client(timeout=_PAGE_SECONDS, follow_redirects=False, trust_env=False) as client:
        with client.stream("GET", PUBLIC_URL.format(code=code)) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                if monotonic() > deadline:
                    raise TimeoutError("公开页面读取超时")
                if len(body) + len(chunk) > MAX_BYTES:
                    raise ValueError("公开页面超出大小上限")
                body.extend(chunk)
            return bytes(body).decode(response.encoding or "utf-8", errors="strict")


# 查询失败时只返回公开字段，不暴露请求上下文或伪造可用额度。
def _unavailable(code):
    return {
        "fund_code": code, "platform": "天天基金", "source": PUBLIC_URL.format(code=code),
        "evidence_scope": "public_only", "account_eligible": None,
        "daily_remaining_rmb": None, "purchase_status": "unknown",
        "subscription_fee_rate_pct": None, "min_purchase_rmb": None,
        "public_daily_limit_rmb": None, "is_trade_instruction": False,
        "payment_rmb": 0.0, "error_kind": "public_source_unavailable",
    }


# 每只代码独立失败，排队超出等待期限的任务不再发起请求。
def _read_option(code, reader, now, deadline=None):
    if deadline is not None and monotonic() >= deadline:
        return _unavailable(code)
    try:
        return parse_public_purchase_page(code, reader(code), now=now)
    except Exception:  # 第三方页面或解析器异常均按单只基金失败处理，避免异常任务进入共享缓存。
        return _unavailable(code)


# 合并并发请求，成功与失败使用不同缓存时长，失效时禁止回退到旧值。
def _get_or_submit(code, now, deadline):
    with _LOCK:
        started = monotonic()
        cached = _CACHE.get(code)
        if cached is not None:
            timestamp, task = cached
            if not task.done():
                return task
            ttl = _ERROR_CACHE_SECONDS if task.result().get("error_kind") else _CACHE_SECONDS
            if started - timestamp < ttl:
                return task
        task = _WORKERS.submit(_read_option, code, _fetch_page, now, deadline)
        _CACHE[code] = started, task
        return task


# 不预取未指定的代码，外部调用只能得到独立副本。
def fetch_current_public_options(codes, *, fetch_page=None, now=None):
    """只读取本次请求的白名单代码，最长等待一个批次，不调用模型或写入数据库。"""
    selected = sorted({code for code in codes if isinstance(code, str) and code in RESEARCH_CODES})
    if not selected:
        return []
    if fetch_page is not None:
        # 合成测试不访问也不污染线上缓存。
        return [_read_option(code, fetch_page, now) for code in selected]
    deadline = monotonic() + _BATCH_SECONDS
    tasks = {code: _get_or_submit(code, now, deadline) for code in selected}
    done, _ = wait(tasks.values(), timeout=max(0.0, deadline - monotonic()))
    return [dict(task.result()) if task in done else _unavailable(code) for code, task in tasks.items()]
