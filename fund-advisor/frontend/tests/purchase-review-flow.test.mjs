import test from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { createContext, Script } from 'node:vm'
import { parse } from '@vue/compiler-sfc'
import { compile } from '@vue/compiler-ssr'
import { computed, createSSRApp, reactive, ref, watch } from 'vue'
import { renderToString } from 'vue/server-renderer'
import * as channel from '../src/utils/purchaseChannel.js'
import * as confirmation from '../src/utils/purchaseConfirmation.js'

const now = Date.parse('2026-10-15T14:18:00+08:00')
const created = '2026-10-15 14:10:00'
const action = {
  fund_code: '013308', fund_name: '合成测试基金', action: 'increase', action_amount: 0,
  raw_action_amount: 9876.54, policy_status: 'blocked', policy_reasons: ['purchase_channel_unverified'],
}
const report = { actions: [action], execution_policy: { purchase_channel_gate: true, data_quality_ready: true } }
const chosen = {
  fund_code: action.fund_code, platform: '支付宝', payment_method: '银行卡', purchase_status: 'open',
  subscription_fee_rate_pct: 0.15, min_purchase_rmb: 1, verified_capacity_rmb: 15, account_eligible: true,
}
const response = {
  readonly: true, confirmation_saved: false, auto_order: false, email_sent: false, holdings_updated: false,
  report_id: 7, nonzero_action_count: 1, preview_at: new Date(now).toISOString(), valid_until: new Date(now + 300000).toISOString(),
  delivery_actions: [{
    ...chosen, action: 'buy', reasons: [], payment_rmb: 12, estimated_fee_rmb: 0.02, estimated_net_investment_rmb: 11.98,
    observed_at: new Date(now).toISOString(), fund_name: '合成测试基金',
  }],
}

// 使用固定的上海工作日，避免测试结果依赖系统时钟及默认时区。
class FixtureDate extends Date {
  // 无参时返回固定时间，显式参数仍按正常日期解析。
  constructor(...args) { super(...(args.length ? args : [now])) }
  // Vue 定时刷新和点击校验共享同一个时间。
  static now() { return now }
}

// 执行真实组件脚本，只替换时间、生命周期和网络，杜绝连接真实服务。
async function setupComponent(path, bindings, mocks = {}) {
  const { descriptor } = parse(await readFile(new URL('../src/' + path, import.meta.url), 'utf8'))
  let mount
  const context = createContext({
    ref, computed, reactive, watch, Date: FixtureDate, ...channel, ...confirmation,
    onMounted: fn => { mount = fn }, onBeforeUnmount: () => {}, setInterval: () => {},
    fetch: () => assert.fail('不应访问网络'), ...mocks,
  })
  const code = descriptor.scriptSetup.content.replace(/^import .*$/gm, '')
  new Script(code + '\nglobalThis.ui = { ' + bindings + ' }').runInContext(context)
  return { ui: context.ui, mount, descriptor }
}

// 渲染真实模板和脚本产生的状态，验证用户实际能看见的文字与金额。
async function panel(request, value = channel.purchaseReviewState(report, created, now)) {
  const props = reactive({ reportId: 7, review: value })
  const { ui, descriptor } = await setupComponent('components/PurchaseConfirmation.vue',
    'form, methods, inputHint, acknowledge, acknowledged, observedAt, clock, current, payment, result, busy, statusLabel, error, preview, resetConfirmation, shanghaiTime, reasonText, formatRmb',
    { defineProps: () => props, requestPurchaseConfirmation: request })
  const compiled = compile(descriptor.template.content, { mode: 'function' })
  const ssrRender = new Function('require', compiled.code)(createRequire(import.meta.url))
  const html = () => renderToString(createSSRApp({ ssrRender, setup: () => ({ ...ui, review: props.review }) }))
  return { ui, html }
}

test('首屏使用服务端报告编号，历史请求乱序或编号错配时不显示旧报告', async () => {
  let release
  const pending = new Promise(resolve => { release = resolve })
  const calls = []
  const fixture = report_id => ({ found: true, report, generated_at: created, report_id })
  const { ui, mount } = await setupComponent('views/AdvisorView.vue',
    'activeReportId, purchaseReview, report, loadReportById, error', {
      fetch: async (url, options) => {
        calls.push([url, options])
        const routes = {
          '/api/advisor/report': fixture(7), '/api/advisor/report/9': fixture(9),
          '/api/advisor/report/8': pending, '/api/advisor/report/11': fixture(12),
        }
        return { ok: true, json: async () => routes[url] || { items: [] } }
      },
    })
  await mount()
  assert.equal(ui.activeReportId.value, 7)
  assert.equal(ui.purchaseReview.value.state, 'pending')
  const old = ui.loadReportById(8)
  assert.equal(ui.report.value, null)
  await ui.loadReportById(9)
  release(fixture(8))
  await old
  assert.equal(ui.activeReportId.value, 9)
  await ui.loadReportById(11)
  assert.equal(ui.activeReportId.value, null)
  assert.equal(ui.report.value, null)
  assert.match(ui.error.value, /编号不一致/)
  assert.ok(calls.every(([, options]) => !options?.method || options.method === 'GET'))
})

test('旧版、过期、未来、时段外及周末不展示填写入口，严格按北京时间和较早截止时间判断', async () => {
  const state = (time, day = created) => channel.purchaseReviewState(report, day, Date.parse(time + '+08:00'))
  assert.equal(channel.purchaseReviewState({}, created, now).state, 'legacy')
  assert.equal(state('2026-10-15T14:09:59').state, 'expired')
  assert.equal(state('2026-10-15T14:40:00').state, 'expired')
  assert.equal(state('2026-10-15T14:45:00', '2026-10-15 14:20:00').state, 'closed')
  assert.equal(state('2026-10-17T14:20:00', '2026-10-17 14:15:00').state, 'closed')
  assert.equal(state('2026-10-15T14:44:59', '2026-10-15 14:20:00').expiresAt, Date.parse('2026-10-15T06:45:00Z'))
  const { html } = await panel(null, state('2026-10-15T14:40:01'))
  assert.match(await html(), /报告已失效/)
  assert.doesNotMatch(await html(), /<fieldset|<input|9876\.54/)
})

test('预算、冷却、交易日及硬性风险限制均不提供确认入口，不自动选择次优基金', () => {
  const review = actions => channel.purchaseReviewState({ ...report, actions }, created, now)
  for (const reason of ['daily_buy_limit_reached', 'consecutive_trading_day_cooldown', 'hard_risk_limit', 'cash_unavailable',
    'non_trading_day', 'trading_calendar_unavailable', 'single_fund_daily_limit']) {
    const blocked = review([{ ...action, policy_reasons: ['purchase_channel_unverified', reason] }])
    assert.equal(blocked.state, 'idle')
    assert.ok(!blocked.message.includes(reason))
  }
  assert.equal(review([{ ...action, action: 'hold' }]).state, 'idle')
  assert.equal(review([{ ...action, friction_held: true }]).state, 'idle')
  assert.equal(review([{ ...action, risk_hits: ['hard_drawdown_stop'] }]).state, 'idle')
  assert.equal(review([{ ...action, raw_action_amount: 0 }]).state, 'idle')
  assert.equal(review([action, { ...action, fund_code: '018044' }]).state, 'idle')
  assert.equal(review([{ ...action, fund_code: '999999' }]).state, 'idle')
  assert.deepEqual(review([action]).fund, { fund_code: action.fund_code, fund_name: action.fund_name })
})

test('只带入唯一基金代码，暂停、未知、预约、金额不足均不试算，换渠道清除资格和金额', async () => {
  let requests = 0
  const { ui, html } = await panel(async () => { requests++ })
  assert.match(await html(), /渠道待核验/)
  assert.doesNotMatch(await html(), /9876\.54/)
  assert.deepEqual({ ...ui.form }, { ...confirmation.blankPurchaseConfirmation(), fund_code: action.fund_code })
  for (const change of [{ purchase_status: 'unknown' }, { purchase_status: 'paused' }, { purchase_status: 'reservation' },
    { subscription_fee_rate_pct: null }, { verified_capacity_rmb: 0 }, { account_eligible: false }]) {
    Object.assign(ui.form, chosen, change)
    assert.ok(ui.inputHint.value)
    ui.acknowledge(true)
    await ui.preview()
  }
  assert.equal(requests, 0)
  Object.assign(ui.form, chosen)
  ui.acknowledge(true)
  ui.form.payment_method = '余额宝'
  assert.equal(ui.form.account_eligible, false)
  assert.equal(ui.form.subscription_fee_rate_pct, null)
  assert.equal(ui.form.verified_capacity_rmb, null)
  assert.equal(ui.form.purchase_status, 'unknown')
  assert.equal(ui.acknowledged.value, false)
})

test('只展示本次服务端含费付款，过期后清除正数，重新核验不沿用旧证据', async () => {
  const { ui, html } = await panel(async (id, payload) => {
    assert.equal(id, 7)
    assert.equal(payload.fund_code, action.fund_code)
    assert.equal(payload.verified_capacity_rmb, '15')
    assert.ok(!JSON.stringify(payload).includes('9876.54'))
    return response
  })
  Object.assign(ui.form, chosen)
  ui.acknowledge(true)
  await ui.preview()
  const active = await html()
  assert.match(active, /含费付款预览/)
  assert.match(active, /总付款 12.00 元/)
  assert.match(active, /净投入 11.98 元/)
  assert.doesNotMatch(active, /9876\.54/)
  ui.clock.value = Date.parse(response.valid_until)
  const expired = await html()
  assert.match(expired, /预览已过期/)
  assert.doesNotMatch(expired, /总付款 12.00|净投入 11.98|9876\.54/)
  ui.resetConfirmation()
  assert.equal(ui.observedAt.value, '')
  assert.equal(ui.form.verified_capacity_rmb, null)
})

test('服务端复核为零时解释原因，错基金、错报告、多笔、金额异常和超时响应不显示正数', async () => {
  const [item] = response.delivery_actions
  for (const patch of [{ report_id: 9 }, { delivery_actions: [item, item] }, { valid_until: new Date(now + 301000).toISOString() },
    ...[{ payment_rmb: 16 }, { estimated_fee_rmb: null }, { payment_rmb: true }, { reasons: ['hard_risk_limit'] },
      { action: 'none' }, { fund_code: '018044' }, { platform: '天天基金' }, { observed_at: null }]
      .map(change => ({ delivery_actions: [{ ...item, ...change }] }))]) {
    assert.equal(channel.confirmedPayment({ ...response, ...patch }, 7, chosen, item.observed_at), null)
  }
  const { ui, html } = await panel(async () => ({
    ...response, nonzero_action_count: 0,
    delivery_actions: [{ ...item, action: 'none', payment_rmb: 0, reasons: ['hard_risk_limit'] }],
  }))
  Object.assign(ui.form, chosen)
  ui.acknowledge(true)
  await ui.preview()
  const blocked = await html()
  assert.match(blocked, /不操作 · 0.00元/)
  assert.match(blocked, /风险上限/)
  assert.doesNotMatch(blocked, /总付款 12.00|净投入 11.98|9876\.54/)
})
