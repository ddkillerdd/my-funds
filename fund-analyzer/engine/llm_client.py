"""
LLM Client for FundAnalyzer

Encapsulates API calls to NewAPI gateway with:
- Fallback chain supplied by the application configuration
- Rate-limit-safe serial calls
- JSON parsing with validation
- Timeout/retry logic
"""

from __future__ import annotations
import json
import re
import time
import logging
import uuid
from typing import Optional, Dict, Any, List

import httpx

from .action_mapping import normalize_action_name

logger = logging.getLogger(__name__)


class LLMAPIError(RuntimeError):
    """保留HTTP状态供重试判断，但不携带上游响应正文。"""

    # 仅保存非敏感状态码，避免异常链把模型正文写入日志。
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"LLM_HTTP_{status_code}")


class LLMAuthenticationError(LLMAPIError):
    """认证失败专用异常，供上层在不解析文本时识别。"""


class LLMStructuredResponseError(RuntimeError):
    """保存脱敏结构化响应诊断，不保存模型正文或上游任意文本。"""

    # 仅记录有限诊断字段，保证异常文本可直接进入安全日志。
    def __init__(self, code: str, finish_reason: Optional[str] = None,
                 prompt_tokens: Optional[int] = None,
                 completion_tokens: Optional[int] = None,
                 budget_exhausted: bool = False):
        self.code = code if code in {
            "choices_missing", "content_missing", "reasoning_only",
            "response_truncated", "content_filtered", "abnormal_finish",
            "invalid_json",
        } else "abnormal_finish"
        self.finish_reason = finish_reason if finish_reason in {
            "stop", "length", "content_filter", "tool_calls", "function_call",
        } else ("unknown" if finish_reason is not None else "missing")
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.budget_exhausted = bool(budget_exhausted)
        super().__init__(self.code)


# 只接受非负整数用量，过滤 bool、浮点数及供应方任意值。
def _safe_usage_count(usage: Any, key: str) -> Optional[int]:
    if not isinstance(usage, dict):
        return None
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class LLMConfig:
    """LLM API configuration with multi-model support."""

    def __init__(
        self,
        api_base: str,
        api_key: str,
        primary_model: str = "mimo-v2.5-pro",
        fallback_models: Optional[List[str]] = None,
        default_timeout: float = 60.0,
        fallback_timeout: float = 90.0,
        max_retries_per_model: int = 1,
        # --- v5: 按角色分配模型 ---
        model_assignments: Optional[Dict[str, str]] = None,
        opencode_session_id: Optional[str] = None,
    ):
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.primary_model = primary_model
        self.fallback_models = fallback_models or ["mimo-v2.5"]
        self.default_timeout = default_timeout
        self.fallback_timeout = fallback_timeout
        if isinstance(max_retries_per_model, bool) or not isinstance(max_retries_per_model, int) or max_retries_per_model < 0:
            raise ValueError("模型重试次数必须为非负整数")
        self.max_retries_per_model = max_retries_per_model
        # 按步骤/视角指定的模型（优先于 primary_model）
        self.model_assignments = model_assignments or {}
        # NewAPI 的 opencode 路由要求同一轮分析携带稳定会话标识。
        self.opencode_session_id = (
            (opencode_session_id or "").strip()
            or f"fund-advisor-{uuid.uuid4().hex}"
        )


class LLMClient:
    """Thin wrapper around OpenAI-compatible chat completions API."""

    def __init__(self, config: LLMConfig, http_client: Optional[httpx.Client] = None):
        self.config = config
        self._http = http_client or httpx.Client(timeout=config.default_timeout)
        self._call_count = 0
        self._failure_count = 0
        self._fallback_count = 0
        self._models_used: Dict[str, str] = {}

    @property
    def call_count(self) -> int:
        return self._call_count

    @property
    def failure_count(self) -> int:
        return self._failure_count

    @property
    def fallback_count(self) -> int:
        return self._fallback_count

    @property
    def models_used(self) -> Dict[str, str]:
        return self._models_used.copy()

    def call(
        self,
        prompt: str,
        temperature: float = 0.3,
        max_tokens: int = 4096,
        timeout: Optional[float] = None,
        step_label: str = "",
        model: Optional[str] = None,  # v5: override model per call
        json_mode: bool = False,  # v7.1: force JSON object output via response_format
    ) -> str:
        """
        Call LLM with fallback chain.

        If `model` is given, it overrides the primary and becomes
        the only model tried (no fallback — caller should handle retry).
        If `model` is None, the full primary→fallback chain is used.

        Returns:
            Raw response text.

        Raises:
            RuntimeError if ALL models fail.
        """
        self._call_count += 1

        if model:
            models_to_try = [model]
        else:
            # 保留配置顺序，但同一模型不能因重复配置再尝试一轮。
            models_to_try = list(dict.fromkeys([
                self.config.primary_model, *self.config.fallback_models,
            ]))

        last_error = None
        authentication_failed = False

        for i, model in enumerate(models_to_try):
            is_fallback = i > 0
            t = timeout or (
                self.config.fallback_timeout if is_fallback else self.config.default_timeout
            )

            # JSON模式同样遵守显式预算，不能暗中增加请求次数。
            max_retries = self.config.max_retries_per_model

            for attempt in range(max_retries + 1):
                effective_prompt = prompt
                if json_mode and attempt > 0:
                    strict = "\n\n[硬性要求] 绝对禁止输出散文/思考/讨论。只输出一个合法的 JSON 对象, 不含任何前后缀或 markdown 代码块。"
                    effective_prompt = prompt + strict * attempt
                try:
                    request_tokens = max_tokens
                    if (json_mode and attempt > 0 and isinstance(last_error, LLMStructuredResponseError)
                            and last_error.budget_exhausted
                            and max_tokens == 3072
                            and (step_label == "cross_val" or step_label.startswith("debate_"))):
                        request_tokens = 6144
                    result = self._call_once(model, effective_prompt, temperature, request_tokens, t, json_mode)
                    # 中转服务可能忽略 response_format，解析不到 JSON 时触发重试。
                    if json_mode:
                        parsed = parse_json_response(result)
                        if parsed is None:
                            raise LLMStructuredResponseError("invalid_json")
                    if is_fallback:
                        self._fallback_count += 1
                    self._models_used[step_label or f"call_{self._call_count}"] = model
                    return result
                except Exception as e:
                    last_error = e
                    # 只记录错误类别与状态码，不回显响应、提示词或错误正文。
                    status_code = getattr(e, "status_code", None)
                    diagnostic = ""
                    if isinstance(e, LLMStructuredResponseError):
                        diagnostic = (
                            " code=%s finish_reason=%s prompt_tokens=%s completion_tokens=%s"
                            % (e.code, e.finish_reason, e.prompt_tokens, e.completion_tokens)
                        )
                    logger.warning(
                        "[%s] model=%s attempt=%s failed: category=%s http_status=%s%s",
                        step_label, model, attempt + 1, type(e).__name__, status_code, diagnostic,
                    )
                    if status_code in (401, 403):
                        authentication_failed = True
                        break
                    if isinstance(e, LLMAPIError) and 400 <= e.status_code < 500 and e.status_code not in (408, 429):
                        break
                    if attempt < max_retries:
                        time.sleep(2)
            if authentication_failed:
                break

        self._failure_count += 1
        if isinstance(last_error, LLMAPIError) and last_error.status_code in (401, 403):
            raise LLMAuthenticationError(last_error.status_code) from None
        raise RuntimeError(
            f"LLM call failed after trying all models ({len(models_to_try)}). "
            f"Error category: {type(last_error).__name__}"
        ) from None

    def _call_once(
        self,
        model: str,
        prompt: str,
        temperature: float,
        max_tokens: int,
        timeout: float,
        json_mode: bool = False,
    ) -> str:
        """Single API call."""
        url = f"{self.config.api_base}/chat/completions"

        payload = {
            "model": model,
            "messages": [
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        # v7.1: 强制 JSON 对象输出。部分中转模型默认倾吐散文
        # (把字段当讨论对象而非输出 JSON), 导致 parse_json_response 找不到 JSON
        # 而大儒 fallback。实测 response_format={"type":"json_object"} 完美返回纯 JSON。
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "x-opencode-session": self.config.opencode_session_id,
        }

        start = time.time()
        response = self._http.post(url, json=payload, headers=headers, timeout=timeout)
        elapsed = time.time() - start

        if response.status_code != 200:
            raise LLMAPIError(response.status_code)

        data = response.json()
        logger.info(
            f"[{self._call_count}] model={model} temp={temperature} "
            f"tokens={max_tokens} elapsed={elapsed:.1f}s"
        )

        # Extract content
        choices = data.get("choices", []) if isinstance(data, dict) else []
        if not isinstance(choices, list) or not choices:
            if json_mode:
                usage = data.get("usage", {}) if isinstance(data, dict) else {}
                raise LLMStructuredResponseError(
                    "choices_missing", prompt_tokens=_safe_usage_count(usage, "prompt_tokens"),
                    completion_tokens=_safe_usage_count(usage, "completion_tokens"),
                )
            raise RuntimeError("LLM_CHOICES_MISSING")

        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message", {})
        message = message if isinstance(message, dict) else {}
        content = message.get("content")
        finish_raw = choice.get("finish_reason")
        finish_reason = finish_raw if isinstance(finish_raw, str) else None
        usage = data.get("usage", {}) if isinstance(data, dict) else {}
        prompt_tokens = _safe_usage_count(usage, "prompt_tokens")
        completion_tokens = _safe_usage_count(usage, "completion_tokens")

        # RFC-014 修复: content 可能为 None 或空字符串(推理模型先推理后回答,
        # 当 reasoning_tokens 占满 max_tokens 时 content 为空)。
        # 兼容三套字段: content / reasoning_content(opencode·deepseek) / reasoning(NIM)
        if json_mode and finish_raw is not None and not isinstance(finish_raw, str):
            raise LLMStructuredResponseError(
                "abnormal_finish", "unknown", prompt_tokens, completion_tokens,
            )
        # 非正常结束优先分类，避免 content_filter 或未知终止被误判为可扩额。
        if json_mode and finish_reason not in (None, "stop", "length", "content_filter"):
            raise LLMStructuredResponseError(
                "abnormal_finish", finish_reason, prompt_tokens, completion_tokens,
            )
        if json_mode and finish_reason == "content_filter":
            raise LLMStructuredResponseError(
                "content_filtered", finish_reason, prompt_tokens, completion_tokens,
            )
        if json_mode and finish_reason == "length":
            raise LLMStructuredResponseError(
                "response_truncated", finish_reason, prompt_tokens, completion_tokens, True,
            )
        if content is not None and not isinstance(content, str):
            if json_mode:
                raise LLMStructuredResponseError(
                    "content_missing", finish_reason, prompt_tokens, completion_tokens,
                )
            raise RuntimeError("LLM_CONTENT_MISSING")
        if not isinstance(content, str) or not content.strip():
            # 结构化分析只认可正式content，不能把推理草稿作为可执行结论。
            if json_mode:
                reasoning = message.get("reasoning_content") or message.get("reasoning")
                has_reasoning = isinstance(reasoning, str) and bool(reasoning.strip())
                exhausted = bool(has_reasoning and completion_tokens is not None and completion_tokens >= max_tokens)
                code = "reasoning_only" if has_reasoning else "content_missing"
                raise LLMStructuredResponseError(
                    code, finish_reason, prompt_tokens, completion_tokens, exhausted,
                )
            reasoning = message.get("reasoning_content") or message.get("reasoning")
            if reasoning and isinstance(reasoning, str) and reasoning.strip():
                content = reasoning
            else:
                raise RuntimeError("LLM_CONTENT_MISSING")

        return content.strip()


def parse_json_response(raw: str) -> Optional[Dict[str, Any]]:
    """
    Extract JSON from LLM response.
    Handles:
    - Pure JSON
    - JSON inside ```json ... ```
    - JSON inside ``` ... ```
    - JSON with trailing text
    Ensures the returned value is a dict (LLM sometimes returns a top-level array;
    in that case we take the first dict element so callers can safely .get()).
    """

    # 将兼容包装转换为对象；数组、双层字符串仍沿用原有兼容规则。
    def _coerce(value):
        # JSON string double-wrap
        if isinstance(value, str):
            try:
                return _coerce(json.loads(value))
            except (json.JSONDecodeError, TypeError):
                return None
        if isinstance(value, dict):
            return value
        if isinstance(value, list):
            # LLM sometimes wraps the object in an array: [{...}] → take first dict
            for item in value:
                if isinstance(item, dict):
                    return item
                if isinstance(item, str):
                    try:
                        d = json.loads(item)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(d, dict):
                        return d
            return None
        return None

    if not raw:
        return None

    # Try pure JSON first
    try:
        return _coerce(json.loads(raw))
    except json.JSONDecodeError:
        pass

    # Try extracting from ```json blocks
    patterns = [
        r"```json\s*([\s\S]*?)\s*```",
        r"```\s*([\s\S]*?)\s*```",
    ]

    for pattern in patterns:
        matches = re.findall(pattern, raw)
        for match in matches:
            try:
                coerced = _coerce(json.loads(match))
                if coerced is not None:
                    return coerced
            except json.JSONDecodeError:
                continue

    # Try finding JSON object boundaries (multiple candidates, pick best)
    best_result = None
    best_key_count = -1
    
    # 由标准JSON解码器处理引号、转义及字符串内括号，不再直接数括号。
    decoder = json.JSONDecoder()
    start_pos = 0
    while start_pos < len(raw):
        match = re.search(r"[\{\[]", raw[start_pos:])
        if match is None:
            break
        start = start_pos + match.start()
        try:
            candidate, end_pos = decoder.raw_decode(raw, start)
        except json.JSONDecodeError:
            start_pos = start + 1
            continue
        candidate = _coerce(candidate)
        if candidate is not None and len(candidate) > best_key_count:
            best_result = candidate
            best_key_count = len(candidate)
        start_pos = end_pos
    
    if best_result is not None:
        logger.info(f"Extracted JSON with {best_key_count} top-level keys from response (non-pure JSON)")
        return _coerce(best_result)

    logger.warning("模型响应无法解析为JSON对象；已隐藏响应正文，字符数=%s", len(raw))
    return None


def validate_diagnosis_json(data: Dict[str, Any], schema_name: str = "unknown") -> List[str]:
    """
    Validate that a parsed JSON dict has the required structure for a diagnosis.
    Returns list of missing fields (empty = valid).
    """
    errors = []

    # Common fields for view diagnoses
    if schema_name in ("trend", "risk", "value", "technical"):
        for field in ("overall_score", "diagnosis", "key_risk", "key_opportunity", "confidence"):
            if field not in data and field != f"overall_{schema_name}_score":
                pass  # will check aliases

        if "diagnosis" not in data:
            errors.append(f"{schema_name}: missing 'diagnosis' field")
        elif not isinstance(data["diagnosis"], list):
            errors.append(f"{schema_name}: 'diagnosis' is not a list")
        elif len(data["diagnosis"]) == 0:
            errors.append(f"{schema_name}: 'diagnosis' is empty")

        for field in ("confidence",):
            if field in data and not isinstance(data[field], (int, float)):
                errors.append(f"{schema_name}: '{field}' is not numeric")

    elif schema_name == "debate":
        for field in ("contradictions", "consensus_level", "health_score", "strengths", "risks", "action", "confidence"):
            if field not in data:
                errors.append(f"debate: missing '{field}'")

    elif schema_name == "portfolio":
        for field in ("overall_health_score", "concentration_risk", "correlation_issues", "strengths", "weaknesses"):
            if field not in data:
                errors.append(f"portfolio: missing '{field}'")

    return errors


# ============================================================
#  PURE CALCULATION FALLBACK
# ============================================================

def fallback_trend_diagnosis(qi) -> Dict[str, Any]:
    """Generate trend diagnosis from quant indicators alone (no LLM)."""
    t = qi.trend
    score = t.trend_strength or 50
    return {
        "overall_trend_score": score,
        "trend_direction": t.trend_direction,
        "trend_strength_label": (
            "强势" if score >= 70 else "偏强" if score >= 55 else
            "中性" if score >= 45 else "偏弱" if score >= 30 else "弱势"
        ),
        "diagnosis": [
            {
                "claim": f"净值{t.current_nav:.4f}处于区间" + (
                    "上方,趋势偏强" if t.trend_direction == "up" else "中部,方向不明确"
                ),
                "confidence": 0.6,
                "evidence": f"(净值={t.current_nav:.4f}, MA20={t.ma20})",
                "sentiment": "positive" if t.trend_direction == "up" else "neutral",
            }
        ],
        "key_risk": "降级分析 — 基于纯量化指标推断",
        "key_opportunity": "",
        "confidence": 0.4,
        "uncertainties": ["LLM调用失败, 使用降级分析"],
    }


def fallback_risk_diagnosis(qi) -> Dict[str, Any]:
    r = qi.risk
    vol = r.annual_volatility_pct or 20
    score = max(0, 100 - int(vol * 2))
    return {
        "overall_risk_score": score,
        "risk_level": r.volatility_regime,
        "diagnosis": [
            {
                "claim": f"年化波动率{vol}%，处于{r.volatility_regime}风险区间",
                "confidence": 0.7,
                "evidence": f"(年化波动率={vol}%)",
                "sentiment": "negative" if vol > 20 else "neutral",
            }
        ],
        "key_risk": "降级分析 — 基于纯量化指标推断",
        "key_opportunity": "",
        "confidence": 0.4,
        "uncertainties": ["LLM调用失败, 使用降级分析"],
    }


def fallback_value_diagnosis(qi) -> Dict[str, Any]:
    e = qi.efficiency
    sharpe = e.sharpe_ratio or 0
    score = int(min(100, sharpe * 50))
    return {
        "overall_value_score": score,
        "diagnosis": [
            {
                "claim": f"Sharpe {sharpe:.2f}，" + ("性价比可接受" if sharpe > 0.5 else "性价比偏低"),
                "confidence": 0.6,
                "evidence": f"(Sharpe={sharpe:.2f})",
                "sentiment": "positive" if sharpe > 1 else "neutral" if sharpe > 0.5 else "negative",
            }
        ],
        "key_risk": "降级分析 — 基于纯量化指标推断",
        "key_opportunity": "",
        "confidence": 0.4,
        "uncertainties": ["LLM调用失败, 使用降级分析"],
    }


def fallback_technical_diagnosis(qi) -> Dict[str, Any]:
    mo = qi.momentum
    rsi = mo.rsi_14 or 50
    if rsi > 60:
        score = 70
    elif rsi < 40:
        score = 30
    else:
        score = 50
    return {
        "overall_tech_score": score,
        "diagnosis": [
            {
                "claim": f"RSI={rsi}，{mo.rsi_signal}信号",
                "confidence": 0.6,
                "evidence": f"(RSI14={rsi})",
                "sentiment": "positive" if rsi > 55 else "negative" if rsi < 45 else "neutral",
            }
        ],
        "key_risk": "降级分析 — 基于纯量化指标推断",
        "key_opportunity": "",
        "confidence": 0.4,
        "uncertainties": ["LLM调用失败, 使用降级分析"],
    }


def fallback_debate(qi, trend, risk, value, technical) -> Dict[str, Any]:
    """
    Fallback debate with quantitative decision rules (RFC-006 方案B).

    Ensures LLM-down still produces differentiated, actionable suggestions
    instead of a blanket "hold" for every fund.
    """
    scores = [
        trend.get("overall_trend_score", 50) if isinstance(trend, dict) else 50,
        risk.get("overall_risk_score", 50) if isinstance(risk, dict) else 50,
        value.get("overall_value_score", 50) if isinstance(value, dict) else 50,
        technical.get("overall_tech_score", 50) if isinstance(technical, dict) else 50,
    ]
    risk_norm = 100 - scores[1]
    avg = int((scores[0] + risk_norm + scores[2] + scores[3]) / 4)

    # Read key quantitative indicators (ground truth)
    sharpe = qi.efficiency.sharpe_ratio if qi.efficiency and qi.efficiency.sharpe_ratio is not None else 0
    sortino = qi.efficiency.sortino_ratio if qi.efficiency and qi.efficiency.sortino_ratio is not None else 0
    current_dd = abs(qi.risk.current_drawdown_pct or 0) if qi.risk else 0
    max_dd = abs(qi.risk.max_drawdown_pct or 0) if qi.risk else 0
    vol = qi.risk.annual_volatility_pct or 0 if qi.risk else 0
    macd_signal = qi.macd.signal or "unknown" if qi.macd else "unknown"
    trend_dir = qi.trend.trend_direction or "unknown" if qi.trend else "unknown"

    # --- Quantitative decision (RFC-006 decision matrix) ---
    # 风险三要素：回撤是否已释放 / 趋势方向 / Sharpe 是否极端负值
    dd_released = max_dd > 0 and current_dd < max_dd * 0.5  # 回撤已大幅释放
    trend_up = trend_dir == "up"
    trend_down = trend_dir == "down"
    sharp_drop = sharpe < -0.5  # 极端负收益
    overbought_risk = vol > 60  # 极端高波动(如单日涨跌幅大)时谨慎加仓

    conditions = []
    if avg < 30 or current_dd > 30 or sharp_drop:
        action_type = "sell"
        change = -50 if current_dd > 30 else -30
        reasoning = f"健康分{avg}+回撤{current_dd:.1f}%+Sharpe{sharpe:.2f}触发清仓线"
        conditions.append("净值跌破MA60 → 全部清仓")
    elif avg < 55 or sharpe < 0:
        # 默认减仓，但若“风险已释放 + 趋势向好”且仅Sharpe略低，不误砍 → hold
        if dd_released and (trend_up or macd_signal == "golden_cross_active"):
            action_type = "hold"
            change = 0
            reasoning = (f"回撤已释放({current_dd:.1f}%)+趋势向好，Sharpe{sharpe:.2f}略低但风险可控，"
                         f"建议持有而非减仓")
            conditions.append("MACD柱 < -0.005 → 转为reduce")
            conditions.append("Sharpe连续2月<0 且趋势转down → 再评估减仓")
        else:
            action_type = "reduce"
            change = -20 if sharpe < 0 else -10
            reasoning = f"Sharpe{sharpe:.2f}偏低，减仓{abs(change)}%控制风险"
            conditions.append("MACD柱 < -0.005 → 追加减仓5%")
            conditions.append(f"当前回撤 > -{max_dd * 0.6:.0f}% → 转为sell")
    elif avg > 75 and sharpe > 1.0 and trend_up:
        action_type = "add"
        change = 10 if not overbought_risk else 0
        reasoning = (f"健康分{avg}+Sharpe{sharpe:.2f}三优信号，建议增持10%"
                     if not overbought_risk else
                     f"健康分{avg}+Sharpe{sharpe:.2f}良好但波动率{vol:.0f}%偏高，暂观望")
        conditions.append("Sharpe连续2月>1.5 → 再增持5%")
    elif macd_signal == "death_cross_active" or trend_down:
        action_type = "watch"
        change = 0
        reasoning = "趋势走弱/MACD死叉，暂持但需监控"
        conditions.append("MACD柱 > 0.005 且持续3日 → 转为hold")
        conditions.append("RSI < 30 → 触发减仓10%")
    else:
        action_type = "hold"
        change = 0
        reasoning = "信号混合，维持当前仓位"
        conditions.append("MACD柱 < -0.005 → 转为reduce")

    # --- Quantitative strengths/risks ---
    risks = []
    if vol > 30:
        risks.append(f"年化波动率{vol:.1f}%属于高风险水平")
    if current_dd > 10:
        risks.append(f"当前回撤{current_dd:.1f}%仍然显著")
    if sharpe < 0.5:
        risks.append(f"Sharpe {sharpe:.2f}低于1.0，风险调整收益不佳")
    if macd_signal == "death_cross_active":
        risks.append("MACD死亡交叉，动能减弱")

    strengths = []
    if sharpe > 1.0:
        strengths.append(f"Sharpe {sharpe:.2f} > 1.0，风险调整收益优秀")
    if sortino > 1.0:
        strengths.append(f"Sortino {sortino:.2f} > 1.0，下行风险控制良好")
    if trend_dir == "up":
        strengths.append("趋势方向向上，均线系统支撑")
    if max_dd > 0 and current_dd < max_dd * 0.5:
        strengths.append(f"当前回撤{current_dd:.1f}%远低于历史最大{max_dd:.1f}%，风险已释放")

    return {
        "contradictions": [],
        "consensus_level": 0.5,
        "consensus_label": "partial_disagreement",
        "health_score": avg,
        "health_label": (
            "良好" if avg >= 70 else "中等偏上" if avg >= 55 else
            "中等" if avg >= 40 else "中等偏下" if avg >= 25 else "较差"
        ),
        "strengths": strengths,
        "risks": risks,
        "action": {
            "type": action_type,
            "confidence": 0.45,
            "reasoning": reasoning,
            "change_pct": change,
            "trigger_conditions": conditions,
            "target_ratio_pct": None,
        },
        "confidence": 0.35,
        "uncertainties": ["LLM调用失败, 使用降级分析(含量化决策)"],
    }


# ============================================================
#  ACTION NORMALIZATION (RFC-006 方案A 后处理校验)
# ============================================================

def normalize_action(action) -> Dict[str, Any]:
    """
    Ensure an action (dict or absent) always contains the RFC-006 fields:
    type / confidence / reasoning / change_pct / trigger_conditions / target_ratio_pct.

    RFC-014: 兼容 PositionAction dict（action/target_weight/... 新字段）。
    新字段保留, 老字段补齐作为超集, 保证历史报告与老消费方不破。
    """
    if isinstance(action, dict):
        act = dict(action)
    else:
        act = {}

    # RFC-014: action 字段同步到 type（PositionAction → 老消费方）
    if "action" in act and "type" not in act:
        act["type"] = act["action"]

    act.setdefault("type", "hold")
    # 统一历史别名，保证 type/action 在后续签名校验中方向一致。
    act["type"] = normalize_action_name(act["type"])
    if "action" in act:
        act["action"] = normalize_action_name(act["action"])
    act.setdefault("confidence", 0.5)
    act.setdefault("reasoning", "")
    if "change_pct" not in act or act["change_pct"] is None:
        act["change_pct"] = 0.0
    act["trigger_conditions"] = act.get("trigger_conditions") or []
    if "target_ratio_pct" not in act:
        act["target_ratio_pct"] = None

    # RFC-014: 目标仓位派生变化百分点（若老字段缺失）
    if act.setdefault("target_weight_pct", act.get("target_ratio_pct")) is not None \
            and "change_weight_pp" not in act:
        act["change_weight_pp"] = round((act["target_weight_pct"] - (act.get("current_weight") or 0.0) * 100), 2)

    # Sanity: change_pct sign must match action type
    t = act["type"]
    cp = float(act["change_pct"] or 0.0)
    if t in ("buy", "increase") and cp < 0:
        act["change_pct"] = abs(cp)
    elif t in ("reduce", "sell", "decrease") and cp > 0:
        act["change_pct"] = -abs(cp)
    elif t in ("hold", "watch"):
        act["change_pct"] = 0.0

    return act
