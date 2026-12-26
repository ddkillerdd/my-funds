import { confirmationFundOptions, confirmationReasonLabel } from './purchaseConfirmation.js'

// 只认可同一上海日期、非未来且30分钟内的渠道快照；旧报告不能当作当前买入指令。
export function isCurrentPurchaseCheck(check, now = new Date()) {
  if (check?.status !== 'checked' || typeof check.observed_at !== 'string') return false
  if (!/(?:Z|[+-]\d{2}:\d{2})$/.test(check.observed_at)) return false
  const observed = new Date(check.observed_at)
  const clock = now instanceof Date ? now : new Date(now)
  const age = clock.getTime() - observed.getTime()
  if (!Number.isFinite(age) || age < 0 || age > 30 * 60 * 1000) return false
  const shanghaiDay = (date) => new Date(date.getTime() + 8 * 3600000).toISOString().slice(0, 10)
  return shanghaiDay(observed) === shanghaiDay(clock)
}

// 兼容旧报告的正向候选，缺少渠道核验时也必须显示待确认提示。
export function isBuyCandidate(action) {
  return ['buy', 'add', 'increase'].includes(action.action)
    || Number(action.action_amount) > 0
    || Number(action.raw_action_amount) > 0
}

// 金额及手续费保留到分，不把小额持仓或费用显示成零。
export function formatRmb(value) {
  return value == null || !Number.isFinite(Number(value))
    ? '未核验'
    : `${Number(value).toFixed(2)} 元`
}

// 将渠道拦截原因转成人话，避免暂停申购与未知费率混成一句模糊错误。
export function channelReasonLabel(reason) {
  const labels = {
    purchase_not_open: '暂停申购或状态未知',
    account_not_confirmed: '尚未确认你的账户能交易',
    quote_source_missing: '缺少代码、平台、支付方式或证据来源',
    unsupported_fee_mode: '特殊收费方式尚不支持试算',
    fee_or_limit_unknown: '费率、起购额或剩余额度未知',
    quote_expired_or_future: '快照过期或时间异常',
    quote_time_invalid: '核验时间缺失或没有时区',
    duplicate_channel_quote: '同一渠道有重复证据，需先消歧',
    below_channel_minimum_or_no_quota: '可用金额不足起购额，或渠道额度已用完',
  }
  return labels[reason] || reason
}

// 公开状态只作渠道线索，绝不转换为账户可买或预约指令。
export function publicStatusLabel(status) {
  return { open: '公开页面显示开放', limited: '公开页面显示限额', paused: '暂停申购' }[status] || '未知'
}

// 未知费率不能显示成零，异常及布尔字段也不能当作数字。
export function publicFeeLabel(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 100 ? `${value}%` : '未知'
}

// 来源链接只由允许的基金代码构造，不能把上游文本变成任意链接。
export function publicSourceUrl(code) {
  return ['013308', '022430', '270042', '018044', '007466', '007467', '007170', '000216', '000217', '016453'].includes(code)
    ? `https://fundf10.eastmoney.com/jjfl_${code}.html` : undefined
}

// 手动请求只读公开入口，无自动刷新、重试或任何账户写入。
export async function queryPublicPurchaseOptions(request = fetch, includeResearch = false) {
  const url = '/api/advisor/purchase-options/public' + (includeResearch ? '?include_research=true' : '')
  const response = await request(url, {
    method: 'GET', signal: AbortSignal.timeout(25000),
  })
  if (!response.ok) throw new Error('公开来源暂不可用')
  const data = await response.json()
  if (data.readonly !== true || data.account_verified !== false || !Array.isArray(data.items)) throw new Error('公开来源返回格式异常')
  return data.items.filter(item => item && publicSourceUrl(item.fund_code) && item.evidence_scope === 'public_only'
    && !item.is_trade_instruction && !item.account_eligible && !item.payment_rmb)
    .sort((a, b) => Number(!!b.is_holding) - Number(!!a.is_holding)
      || Number(!!a.overlap) - Number(!!b.overlap) || String(a.group || '').localeCompare(String(b.group || ''), 'zh-CN'))
}

// 给原报告和当次复核使用同一套原因说明，不展示接口中的任意文本。
export function policyReasonLabel(reason) {
  const labels = {
    cross_validation_failed: '交叉验证未通过或调用失败',
    report_data_quality_not_ready: '报告数据质量不足',
    budget_cap_applied: '已按剩余预算缩小金额',
    policy_unavailable: '执行规则暂不可用',
    quote_date_mismatch: '渠道核验日期与报告日期不一致',
    budget_or_channel_cap_applied: '已按跨平台预算和渠道额度缩小付款',
    buy_direction_invalid: '动作方向与金额不一致',
    hard_risk_limit: '已触及风险上限',
    cash_unavailable: '可用现金不足或未核实',
    non_trading_day: '今天不是交易日',
    trading_calendar_unavailable: '暂时无法核实交易日',
  }
  return Object.hasOwn(labels, reason) ? labels[reason] : confirmationReasonLabel(reason)
}

// 只允许复核纯渠道拦截或原先通过的买入，不向表单传递候选金额。
function reviewableFund(action) {
  if (!['buy', 'add', 'increase'].includes(action?.action)) return false
  const reasons = action.policy_reasons
  if (!Array.isArray(reasons)) return false
  if (action.policy_status === 'blocked') {
    return reasons.length === 1 && reasons[0] === 'purchase_channel_unverified'
      && Number.isFinite(action.raw_action_amount) && action.raw_action_amount > 0
  }
  return ['allowed', 'capped'].includes(action.policy_status)
    && reasons.every(reason => ['budget_or_channel_cap_applied', 'budget_cap_applied'].includes(reason))
    && Number.isFinite(action.action_amount) && action.action_amount > 0
}

// 以接口返回的北京时间判断是否值得填写，仅服务端能复核实际预算并给出付款预览。
export function purchaseReviewState(report, generatedAt, now = Date.now()) {
  const policy = report?.execution_policy
  if (policy?.purchase_channel_gate !== true) {
    return { state: 'legacy', message: '旧版报告没有渠道核验记录，请选择带渠道核验的当天报告。' }
  }
  const created = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(generatedAt)
    ? Date.parse(generatedAt.replace(' ', 'T') + '+08:00') : NaN
  const shanghai = new Date(now + 8 * 3600000)
  const reportExpiry = created + 30 * 60000
  if (!Number.isFinite(created) || !Number.isFinite(now) || now < created || now >= reportExpiry
      || shanghai.toISOString().slice(0, 10) !== generatedAt.slice(0, 10)) {
    return { state: 'expired', message: '报告已超过 30 分钟、跨日或时间异常，请选择当天有效报告。' }
  }
  const time = shanghai.getUTCHours() * 60 + shanghai.getUTCMinutes()
  if ([0, 6].includes(shanghai.getUTCDay()) || time < 14 * 60 || time >= 14 * 60 + 45) {
    return { state: 'closed', message: '当前不在核验时段。仅限工作日北京时间 14:00 至 14:45，交易日以服务器核验为准。' }
  }
  const gates = policy.global_gate_reasons
  if (Array.isArray(gates) && gates.length) {
    return { state: 'idle', message: gates.map(policyReasonLabel).join('；') }
  }
  if (policy.data_quality_ready !== true || policy.fail_closed || report.degradation?.any) {
    return { state: 'idle', message: '分析降级或报告质量不足，核对渠道也不能解除限制。' }
  }
  const actions = Array.isArray(report.actions) ? report.actions : []
  const candidates = actions.filter(reviewableFund)
  const [fund] = confirmationFundOptions(candidates)
  // 老版本可能只标记渠道未核验，遇到原始风控标记也不得引导填写。
  if (fund?.friction_held || fund?.risk_hits?.includes?.('hard_drawdown_stop')) {
    return { state: 'idle', message: policyReasonLabel('hard_risk_limit') }
  }
  if (!fund || candidates.length !== 1) {
    const blocked = actions.find(item => item?.policy_status === 'blocked' && Array.isArray(item.policy_reasons)
      && item.policy_reasons.some(reason => reason !== 'purchase_channel_unverified'))
    const reason = candidates.length > 1 ? '存在多条买入候选，无法单独核验。' : blocked?.policy_reasons.map(policyReasonLabel).join('；')
    return { state: 'idle', message: reason || '本报告没有可单独核验渠道的买入候选，无需填写。' }
  }
  return {
    state: 'pending', fund: { fund_code: fund.fund_code, fund_name: fund.fund_name },
    expiresAt: Math.min(reportExpiry, shanghai.setUTCHours(14, 45, 0, 0) - 8 * 3600000),
  }
}

// 明确列出仍需查验的项目，暂停、预约、未核实与零额度均不能当作开放。
export function purchaseInputHint(form) {
  if (form.purchase_status === 'paused') return '暂停申购，本次不操作，不预约。'
  const missing = []
  if (!form.platform) missing.push('平台')
  if (!form.payment_method) missing.push('支付方式')
  if (form.purchase_status !== 'open') missing.push('当前可申购状态')
  if (!Number.isFinite(form.subscription_fee_rate_pct)) missing.push('实际费率')
  if (!Number.isFinite(form.min_purchase_rmb)) missing.push('起购额')
  if (!Number.isFinite(form.verified_capacity_rmb)) missing.push('可付款额度')
  if (form.account_eligible !== true) missing.push('账户资格')
  if (missing.length) return '待核验：' + missing.join('、')
  if (form.subscription_fee_rate_pct < 0 || form.subscription_fee_rate_pct > 100) return '费率应在 0% 至 100% 之间。'
  if (form.min_purchase_rmb < 0.01 || form.verified_capacity_rmb > 20) return '起购额至少 0.01 元，核实的可付款额度最多填 20 元。'
  if (form.verified_capacity_rmb < form.min_purchase_rmb) return '已核实的额度低于起购额，本次不操作。'
  return ''
}

// 仅展示本次选定渠道的唯一有效结果，核对响应与手填证据，绝不回退到报告原金额。
export function confirmedPayment(result, reportId, form, observedAt) {
  if (purchaseInputHint(form) || result?.report_id !== reportId || result.nonzero_action_count !== 1
    || result.readonly !== true || result.confirmation_saved !== false || result.auto_order !== false
    || result.email_sent !== false || result.holdings_updated !== false || !Array.isArray(result.delivery_actions)) return null
  if (![result.preview_at, result.valid_until, observedAt].every(value => typeof value === 'string'
    && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value)))) return null
  const start = Date.parse(result.preview_at)
  const end = Date.parse(result.valid_until)
  if (start < Date.parse(observedAt) || end <= start || end > start + 5 * 60000 || end > Date.parse(observedAt) + 30 * 60000) return null
  const payments = result.delivery_actions.filter(item => item?.payment_rmb !== 0)
  const [item] = payments
  if (payments.length !== 1 || item?.action !== 'buy' || !Array.isArray(item.reasons) || item.reasons.length
    || item.fund_code !== form.fund_code || item.platform !== form.platform || item.payment_method !== form.payment_method
    || item.subscription_fee_rate_pct !== form.subscription_fee_rate_pct || Date.parse(item.observed_at) !== Date.parse(observedAt)) return null
  const amounts = [item.payment_rmb, item.estimated_fee_rmb, item.estimated_net_investment_rmb]
  if (!amounts.every(n => Number.isFinite(n) && n >= 0 && Math.abs(n * 100 - Math.round(n * 100)) < 1e-6)) return null
  const [gross, fee, net] = amounts.map(n => Math.round(n * 100))
  if (gross !== fee + net || item.payment_rmb > form.verified_capacity_rmb || item.payment_rmb < form.min_purchase_rmb) return null
  return item
}
