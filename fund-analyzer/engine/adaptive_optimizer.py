"""
adaptive_optimizer.py — 自适应参数优化引擎 (RFC-017 · 甲方案)

设计哲学(防过拟合核心)
----------------------
1. 少参数: 只优化 target_vol / friction_band_pp 两个"风险旋钮", 决策内核公式不动。
2. Walk-Forward 样本外验证: 把历史切成 训练段(选参)+ 测试段(盲测),
   "训练段调到最好"不等于"好", 只有未参与优化的测试段跑赢才算数。
3. 稳健性三连查(防"碰巧"):
   - 样本外超额收益 > 0 (跑赢死拿)
   - 样本外超额收益严格高于本类保守默认
   - 最大回撤不超过该风险类别的硬上限
4. 诚实: 若不达门槛, 返回"建议用保守默认", 不硬造参数。
   训练无有效组合或样本外任一回测无效均拒绝采纳，样本外夏普仅作辅助提示。

仅依赖 fund-analyzer 内部模块, 零 LLM、纯 CPU、可复现。供 fund-analyzer 与
fund-advisor 两侧 import; 本文件不写数据库(持久化由桥接层负责)。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Dict, List, Optional

from .simulator import Simulator
from .strategy_config import RiskClass, classify_fund, class_default


# ---------------------------------------------------------------------------
# 产出结构
# ---------------------------------------------------------------------------
@dataclass
class WalkForwardResult:
    """某一组参数在测试段(样本外)上的表现。"""
    target_vol: float
    friction_band_pp: float
    test_excess_pct: float       # 测试段超额收益(相对死拿)
    test_sharpe: float           # 测试段夏普
    test_max_drawdown: float     # 测试段最大回撤(小数)
    test_return_pct: float       # 测试段策略收益
    binary: bool                 # 是否跑赢死拿


@dataclass
class AdaptiveProposal:
    """一次自适应的产出 —— 这是要"推荐给用户确认"的东西。"""
    risk_class: str
    fund_codes: List[str]
    # 训练段选出的最优参数
    best_target_vol: float
    best_friction_band_pp: float
    best_wfe: float              # 兼容旧字段名，实际记录样本外夏普
    avg_test_excess_pct: float   # 最优参数的样本外平均超额
    best_max_drawdown: float     # 最优参数的样本外最大回撤
    default_target_vol: float    # 该类保守默认(对照)
    default_friction_band_pp: float
    # 校验结论
    passed: bool
    reasons: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    # 训练数据覆盖
    train_days: int = 0
    test_days: int = 0
    data_start: str = ""
    data_end: str = ""
    default_test_excess_pct: Optional[float] = None

    @property
    def recommended_target_vol(self) -> float:
        """推荐采用的 target_vol: 通过则用最优, 否则用保守默认。"""
        return self.best_target_vol if self.passed else self.default_target_vol

    @property
    def recommended_friction_band_pp(self) -> float:
        return self.best_friction_band_pp if self.passed else self.default_friction_band_pp


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
# 净值按真实日期升序排列，重复日期和非法净值不能构造额外测试日。
def _nav_series(fund: dict) -> List:
    result = {}
    for point in fund.get("nav_history") or []:
        value = getattr(point, "nav", None)
        day = getattr(point, "date", None)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0 or not isinstance(day, str)):
            raise ValueError("净值或日期不可用")
        if date.fromisoformat(day).isoformat() != day or day in result:
            raise ValueError("净值日期重复或格式异常")
        result[day] = point
    return [result[day] for day in sorted(result)]


# 服务端按最短训练长度内的历史分组，不让测试期涨跌参与选类。
def training_risk_class(fund: dict) -> str:
    try:
        return classify_fund(_nav_series(fund)[:250])
    except ValueError:
        # 有问题的数据交给优化入口整组拒绝，不让异常中断其他类别。
        return RiskClass.MED


def _slice_nav(navs: List, ratio: Optional[float] = None,
               days: Optional[int] = None):
    """截取净值序列的一段。ratio 为 [0,1] 比例(从尾部留多少), 或 days 为具体交易日数。"""
    if not navs:
        return [], ""
    if days:
        return list(navs[-days:]), ""
    r = ratio if ratio is not None else 1.0
    n = int(len(navs) * r)
    return list(navs[-n:]), ""


def _max_drawdown(daily_values: List[float]) -> float:
    """从每日总市值序列算最大回撤(小数, 0.20=20%)。"""
    if not daily_values:
        return 0.0
    peak = -1e18
    mdd = 0.0
    for v in daily_values:
        if v > peak:
            peak = v
        if peak > 0:
            dd = (peak - v) / peak
            if dd > mdd:
                mdd = dd
    return mdd


def _sharpe(daily_values: List[float], rf_annual: float = 0.02) -> float:
    """从每日总市值序列算年化夏普。"""
    if len(daily_values) < 3:
        return 0.0
    rets = []
    prev = None
    for v in daily_values:
        if prev is not None and prev > 0:
            rets.append(v / prev - 1.0)
        prev = v
    if len(rets) < 3:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    sd = math.sqrt(var)
    if sd == 0:
        return 0.0
    daily_rf = (1 + rf_annual) ** (1.0 / 252) - 1
    return math.sqrt(252) * (mean - daily_rf) / sd


# 校验训练和样本外回测的关键指标，返回具体失败原因，空字符串表示有效。
def _backtest_error(result: Optional[dict]) -> str:
    if not isinstance(result, dict) or not result:
        return "回测无有效结果"
    metrics = {
        "excess_pct": "超额收益",
        "max_drawdown": "最大回撤",
        "sharpe": "夏普",
    }
    if "strategy_return_pct" in result:
        metrics["strategy_return_pct"] = "策略收益"
    for key, label in metrics.items():
        value = result.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return f"{label}缺失或无效"
    if result["max_drawdown"] < 0:
        return "最大回撤为负，口径异常"
    return ""


# 回放指定参数，模拟失败或没有有效市值序列时返回空结果。
def _run_backtest(funds: List[dict], target_vol: float, friction_band_pp: float,
                  windows: List[int]) -> Optional[dict]:
    """用给定参数跑一次回测, 返回窗口结果(取最大窗口看整体表现)。"""
    try:
        sim = Simulator(
            initial_amount=1000.0,
            windows=windows,
            # warmup 固定较小值(信号回看), 远小于窗口天数, 避免信号不足跳过导致结果失真
            warmup=min(60, max(windows) - 1),
            target_vol=target_vol,
            friction_band_pp=friction_band_pp,
        )
        report = sim.simulate(funds)
        best_w = max(windows)
        win = report.windows[best_w]
        daily = [d.total_value for d in win.daily]
        if len(daily) != best_w or not all(math.isfinite(value) and value > 0 for value in daily):
            return None
        return {
            "window": best_w,
            "daily": daily,
            "excess_pct": win.excess_return_pct,
            "strategy_return_pct": win.strategy_return_pct,
            "max_drawdown": win.strategy_max_drawdown_pct / 100.0,
            "sharpe": _sharpe(daily),
        }
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 网格搜索默认范围
# ---------------------------------------------------------------------------
_TV_GRID = [0.08, 0.10, 0.12, 0.15, 0.18, 0.20, 0.22, 0.25]
_FR_GRID = [3, 5, 7, 10]
# 参与 WFA 优化的最小净值天数: 短于该值说明历史过短, 强行参与会把同风险类
# 公共窗口(optimize_fund_class 里 min_len)拖短 → 训练/测试切块过小 → quant
# 方差 ddof=0 → NaN。短历史基金仅从“优化样本”剔除, 不删用户持仓/净值。
MIN_NAVS_FOR_WFA = 60
# 训练段网格搜索的评估窗口: 只需相对排序选优, 不必全训练段, 显著提速
_TRAIN_EVAL_WINDOW = 120


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
# 按风险分类训练参数并在独立测试段验证，缺少有效证据时返回本类保守默认。
def optimize_fund_class(funds: List[dict],
                        risk_class: Optional[str] = None,
                        train_ratio: float = 0.60,
                        min_train_days: int = 250,
                        min_test_days: int = 100,
                        tv_grid: Optional[List[float]] = None,
                        fr_grid: Optional[List[int]] = None,
                        progress_cb: Optional[Callable[[str], None]] = None) -> AdaptiveProposal:
    """
    对一组(同类)基金做 Walk-Forward 自适应, 产出推荐参数 + 校验证据。

    Args:
        funds: [{code, name, nav_history}] 同类基金列表。
        risk_class: 风险类别(low/medium/high); None 时按第一只基金特征自动推断。
        train_ratio: 训练段占最近有效历史的比例, 其余为测试段(样本外)。
        min_train_days / min_test_days: 训练/测试段最小交易日数, 不足则判定"数据不足"。
        progress_cb: 进度回调(可选, 供 UI 展示)。
    """
    _log = progress_cb or (lambda m: None)

    # ---- 预处理: 取各类别共同的"最近可交易日窗口" ----
    all_navs = {}
    invalid_data = False
    for f in funds:
        try:
            navs = _nav_series(f)
        except ValueError:
            invalid_data = True
            continue
        if navs:
            all_navs[f["code"]] = navs
    # 剔除历史过短的基金(不参与 WFA 优化样本): 短历史会让同风险类公共窗口被
    # 拖短 → 训练/测试切块过小 → quant 方差 ddof=0 → NaN。仅剔除优化样本,
    # 不删用户持仓与净值。
    short = [c for c, v in all_navs.items() if len(v) < MIN_NAVS_FOR_WFA]
    for c in short:
        all_navs.pop(c)
    if short:
        _log(f"已剔除短历史基金 {len(short)} 只(<{MIN_NAVS_FOR_WFA}天): {short}")

    # 先用本类默认参数构造拒绝结果，全部校验成功后才允许推荐候选。
    first_navs = next(iter(all_navs.values()), [])
    risk_class = risk_class or classify_fund(first_navs[:min_train_days])
    default_cfg = class_default(risk_class)
    proposal = AdaptiveProposal(
        risk_class=risk_class, fund_codes=list(all_navs),
        best_target_vol=default_cfg.target_vol, best_friction_band_pp=default_cfg.friction_band_pp,
        best_wfe=0.0, avg_test_excess_pct=0.0, best_max_drawdown=0.0,
        default_target_vol=default_cfg.target_vol, default_friction_band_pp=default_cfg.friction_band_pp,
        passed=False,
    )
    if invalid_data:
        proposal.reasons.append("存在无效净值或重复、异常日期，不能验证")
        return proposal
    if not all_navs:
        if short:
            proposal.reasons.append(f"优化样本过少(全部历史<{MIN_NAVS_FOR_WFA}天)")
            proposal.notes.append(f"短历史基金:{short}")
        else:
            proposal.reasons.append("无净值数据")
        return proposal

    # 按共同净值日期切分，避免一只基金训练时看见另一只基金的测试期。
    shared = set.intersection(*({p.date for p in navs} for navs in all_navs.values()))
    all_navs = {code: [p for p in navs if p.date in shared] for code, navs in all_navs.items()}
    first_navs = next(iter(all_navs.values()))
    if not first_navs:
        proposal.reasons.append("无共同净值日期，不能验证")
        return proposal
    _log(f"[{risk_class}] 分类完成, 基金数={len(all_navs)}")
    min_len = min(len(v) for v in all_navs.values())
    train_n = int(min_len * train_ratio)
    if min_len >= min_train_days + min_test_days and 0 < train_ratio < 1:
        train_n = min(max(train_n, min_train_days), min_len - min_test_days)
    test_n = min_len - train_n
    _log(f"[{risk_class}] 公共历史={min_len}天, 训练≈{train_n}, 测试≈{test_n}")
    proposal.train_days = train_n
    proposal.test_days = test_n
    proposal.data_start = str(getattr(first_navs[0], "date", ""))
    proposal.data_end = str(getattr(first_navs[-1], "date", ""))
    if train_n < max(1, min_train_days) or test_n < max(1, min_test_days):
        proposal.reasons.append(
            f"数据不足: 训练{train_n}天(需{min_train_days}天)，测试{test_n}天(需{min_test_days}天)"
        )
        return proposal

    # 只传入当前分段的净值，避免测试阶段回看其他区间的记录。
    def _funds_for_slice(navs_map: Dict[str, List]) -> List[dict]:
        out = []
        for code, navs in navs_map.items():
            out.append({"code": code, "name": code, "nav_history": navs})
        return out

    train_funds = _funds_for_slice({c: v[:-test_n] for c, v in all_navs.items()})
    test_funds = _funds_for_slice({c: v[-test_n:] for c, v in all_navs.items()})

    # ---- 训练段网格搜索(选参标准: 样本内夏普, 回撤过大惩罚) ----
    low, high = RiskClass.TARGET_VOL_RANGE[risk_class]
    tv_grid = [v for v in (tv_grid or _TV_GRID) if not isinstance(v, bool) and low <= v <= high]
    fr_grid = [v for v in (fr_grid or _FR_GRID) if not isinstance(v, bool) and 0 <= v <= 100]
    if not tv_grid or not fr_grid:
        proposal.reasons.append("参数超出风险类别允许范围，跳过搜索")
        return proposal
    class_cap = RiskClass.MAX_DRAWDOWN_CAP.get(risk_class, 0.20)

    best_score = -math.inf
    best_params = None
    _log(f"[{risk_class}] 开始训练段网格搜索 {len(tv_grid)}×{len(fr_grid)}={len(tv_grid)*len(fr_grid)} 组")
    for tv in tv_grid:
        for fr in fr_grid:
            # 训练段: 用较短评估窗口(TRAIN_EVAL_WINDOW)回放以提速, 只需相对排序选优
            _w = min(_TRAIN_EVAL_WINDOW, train_n)
            r = _run_backtest(train_funds, tv, fr, windows=[_w])
            if _backtest_error(r):
                continue
            # 评分: 夏普 - 回撤超上限的重罚(甲方案: 求稳)
            score = r["sharpe"]
            if r["max_drawdown"] > class_cap:
                score -= 10.0 * (r["max_drawdown"] - class_cap)
            if score > best_score:
                best_score = score
                best_params = (tv, fr)
    if best_params is None:
        proposal.reasons.append("训练段搜索全部失败，未获得有效回测指标")
        proposal.notes.append("未进行样本外验证，指标零值仅作占位")
        return proposal

    # ---- 测试段(样本外)验证: 用训练段最优参数 + 对照保守默认 ----
    best_tv, best_fr = best_params
    _log(f"[{risk_class}] 训练段选出最优 target_vol={best_tv}, friction={best_fr}")
    proposal.best_target_vol = best_tv
    proposal.best_friction_band_pp = best_fr
    test_opt = _run_backtest(test_funds, best_tv, best_fr, windows=[test_n])
    test_def = _run_backtest(test_funds, default_cfg.target_vol, default_cfg.friction_band_pp,
                             windows=[test_n])
    reasons = proposal.reasons
    notes = proposal.notes
    candidate_error = _backtest_error(test_opt)
    default_error = _backtest_error(test_def)
    if candidate_error:
        reasons.append(f"样本外候选参数{candidate_error}，无法验证")
        notes.append("候选样本外指标零值仅作占位，不参与比较")
    else:
        proposal.avg_test_excess_pct = test_opt["excess_pct"]
        proposal.best_max_drawdown = test_opt["max_drawdown"]
        proposal.best_wfe = test_opt["sharpe"]
    if default_error:
        reasons.append(f"样本外保守默认{default_error}，无法比较")
    if reasons:
        return proposal

    # 候选须同时跑赢持有和保守默认，避免两者均落后于持有时仍被采纳。
    avg_excess = proposal.avg_test_excess_pct
    mdd = proposal.best_max_drawdown
    sharpe = proposal.best_wfe
    def_excess = test_def["excess_pct"]
    proposal.default_test_excess_pct = def_excess
    gain = avg_excess - def_excess
    if not math.isfinite(gain):
        reasons.append("样本外相对增益无效，无法比较")
        return proposal
    notes.append(f"样本外超额(相对持有) {avg_excess:+.2f}%")
    notes.append(f"保守默认超额 {def_excess:+.2f}%, 自适应相对增益 {gain:+.2f}pp")
    if avg_excess <= 0:
        reasons.append(f"样本外未跑赢持有基准(超额{avg_excess:+.2f}%)")
    if gain <= 0:
        reasons.append(f"样本外未跑赢本类保守默认(增益{gain:+.2f}pp), 采纳无优势")
    # 回撤强制约束(硬门槛, 不过则否)
    if mdd > class_cap:
        reasons.append(f"样本外最大回撤{mdd:.1%}>上限{class_cap:.0%}")
    else:
        notes.append(f"样本外最大回撤 {mdd:.1%} ≤ {class_cap:.0%}")
    # 辅助提示(不硬卡): 样本外夏普作为稳健性代理
    if sharpe <= 0.3:
        notes.append(f"样本外夏普偏低({sharpe:.2f}), 收益风险性价比一般")
    else:
        notes.append(f"样本外夏普 {sharpe:.2f}")
    proposal.passed = not reasons
    return proposal
