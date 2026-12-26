<template>
  <section id="purchase-confirmation" class="confirmation-panel" tabindex="-1" aria-label="手动渠道核验">
    <div class="panel-heading">
      <h3>手动渠道核验</h3>
      <strong role="status" class="status">{{ result && !current ? '预览已过期' : statusLabel }}</strong>
    </div>
    <button v-if="result && !current" class="retry" type="button" @click="resetConfirmation">重新核对下单页</button>
    <p v-else-if="review?.state !== 'pending'">{{ review?.message }}</p>
    <fieldset v-else :disabled="busy">
      <legend>{{ review.fund.fund_name }}（{{ review.fund.fund_code }}）</legend>
      <p>仅核对这只基金的当前下单页，{{ shanghaiTime(review.expiresAt) }} 前有效（北京时间）。公开费率不能代替账户优惠，未知请留空。</p>
      <div class="form-grid">
        <label>实际购买平台<select v-model="form.platform"><option value="">请选择</option><option>支付宝</option><option>天天基金</option></select></label>
        <label>支付方式<select v-model="form.payment_method" :disabled="!form.platform"><option value="">请选择</option><option v-for="method in methods" :key="method">{{ method }}</option></select></label>
        <label>下单页状态<select v-model="form.purchase_status" :disabled="!form.payment_method"><option value="unknown">未核实或仅预约</option><option value="open">开放，当前可提交</option><option value="paused">暂停申购</option></select></label>
        <label>实际申购费率（%）<input v-model="form.subscription_fee_rate_pct" :disabled="form.purchase_status !== 'open'" type="number" inputmode="decimal" min="0" max="100" step="any" placeholder="如 0.06，免费请填 0"></label>
        <label>起购额（元）<input v-model="form.min_purchase_rmb" :disabled="form.purchase_status !== 'open'" type="number" inputmode="decimal" min="0.01" step="0.01" placeholder="按下单页填写"></label>
        <label>已核实至少可付款（元）<input v-model="form.verified_capacity_rmb" :disabled="form.purchase_status !== 'open'" type="number" inputmode="decimal" min="0" max="20" step="0.01" placeholder="最多填 20，勿填账户余额"></label>
      </div>
      <label class="check-line"><input v-model="form.account_eligible" :disabled="form.purchase_status !== 'open'" type="checkbox">我已确认当前账户可用此支付方式申购</label>
      <label class="check-line"><input :checked="acknowledged" :disabled="!!inputHint" type="checkbox" @change="acknowledge($event.target.checked)">我已核对当前下单页，确认以上信息仅用于本次试算</label>
      <p v-if="inputHint || !acknowledged" class="input-hint" aria-live="polite">{{ inputHint || '请勾选本次核对声明。' }}</p>
      <button type="button" :disabled="!acknowledged || !!inputHint" @click="preview">{{ busy ? '只读复核中…' : '确认并试算（不买入）' }}</button>
    </fieldset>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="result" class="preview-result" aria-live="polite">
      <article v-if="current && payment">
        <strong>总付款 {{ formatRmb(payment.payment_rmb) }}（含申购费）</strong>
        <p>{{ payment.fund_name }}（{{ payment.fund_code }}） · {{ payment.platform }} · {{ payment.payment_method }}</p>
        <p>预计申购费 {{ formatRmb(payment.estimated_fee_rmb) }}，净投入 {{ formatRmb(payment.estimated_net_investment_rmb) }}。</p>
        <p>预览截至北京时间 {{ shanghaiTime(Date.parse(result.valid_until)) }}。依据本人填写的信息试算，未由平台验证，未预留额度。</p>
      </article>
      <article v-else>
        <strong>不操作 · 0.00元</strong>
        <p v-if="!current">预览已过期或时间异常，请重新核对。</p>
        <p v-for="(item, index) in result.delivery_actions" :key="index">
          {{ item?.fund_name }}（{{ item?.fund_code }}）<template v-if="current"> · {{ reasonText(item) }}</template>
        </p>
      </article>
    </div>
    <p class="boundary">跨平台含费合计每日最多 20 元、每月最多 200 元。不填账号或卡号，不保存本次信息、不发送邮件、不预约、不下单。</p>
  </section>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { confirmedPayment, formatRmb, policyReasonLabel, purchaseInputHint } from '../utils/purchaseChannel.js'
import { blankPurchaseConfirmation, buildPurchaseConfirmationPayload, isConfirmationCurrent, paymentMethods, requestPurchaseConfirmation } from '../utils/purchaseConfirmation.js'

const props = defineProps({ reportId: { type: Number, required: true }, review: { type: Object, required: true } })
const form = reactive(blankPurchaseConfirmation())
const busy = ref(false)
const acknowledged = ref(false)
const observedAt = ref('')
const error = ref('')
const result = ref(null)
const clock = ref(Date.now())
const methods = computed(() => paymentMethods[form.platform] || [])
const inputHint = computed(() => purchaseInputHint(form))
const current = computed(() => props.review?.state === 'pending' && clock.value < props.review.expiresAt
  && isConfirmationCurrent(result.value, clock.value))
const payment = computed(() => current.value && confirmedPayment(result.value, props.reportId, form, observedAt.value))
const statusLabel = computed(() => {
  if (props.review?.state === 'expired' || props.review?.state === 'legacy') return '报告已失效'
  if (props.review?.state !== 'pending' || error.value || form.purchase_status === 'paused') return '不操作'
  if (!result.value) return busy.value ? '复核中' : '渠道待核验'
  return payment.value ? '含费付款预览' : '不操作'
})
let version = 0
let mounted = true
let timer = null
// 只在浏览器挂载后启动失效时钟，SSR不会创建悬挂计时器。
onMounted(() => { timer = setInterval(() => { clock.value = Date.now() }, 1000) })

// 有效期统一使用北京时间，不受访问者系统时区影响。
function shanghaiTime(timestamp) {
  return new Date(timestamp + 8 * 3600000).toISOString().slice(11, 19)
}

// 只解释本次实际返回的安全原因，不读取模型文本或候选金额。
function reasonText(item) {
  if (Array.isArray(item?.reasons) && item.reasons.length) return item.reasons.map(policyReasonLabel).join('；')
  return item?.payment_rmb === 0 ? '无新增资金操作' : '未取得有效付款预览'
}

// 任一字段、报告或候选变化都使旧确认和旧结果失效，不能带着旧勾选改金额。
function invalidate() {
  version += 1
  acknowledged.value = false
  observedAt.value = ''
  result.value = null
  error.value = ''
}
watch(form, invalidate, { flush: 'sync' })
// 切换平台或支付方式后，不能沿用原渠道的资格、费率及剩余额度。
function clearQuote() {
  Object.assign(form, { ...blankPurchaseConfirmation(), fund_code: form.fund_code, platform: form.platform, payment_method: form.payment_method })
}
watch(() => form.platform, () => { form.payment_method = ''; clearQuote() }, { flush: 'sync' })
watch(() => form.payment_method, clearQuote, { flush: 'sync' })
watch(() => form.purchase_status, () => { form.account_eligible = false }, { flush: 'sync' })

// 更换报告、有效期结束或主动重新核对时，只带入当前待核验的代码。
function resetConfirmation() {
  invalidate()
  Object.assign(form, blankPurchaseConfirmation(), { fund_code: props.review?.fund?.fund_code || '' })
}
watch([() => props.reportId, () => props.review?.fund?.fund_code, () => props.review?.expiresAt], resetConfirmation, { immediate: true })

// 时间戳只在主动勾选时记录，重复点击试算不刷新旧下单页证据。
function acknowledge(checked) {
  acknowledged.value = checked
  observedAt.value = checked ? new Date().toISOString() : ''
  result.value = null
  error.value = ''
}

// 发起一次只读试算，丢弃报告或表单改变后的迟到响应，不重试、不保存。
async function preview() {
  if (busy.value || (props.review && (Date.now() >= props.review.expiresAt || inputHint.value || props.review.state !== 'pending'))) return
  const requestVersion = ++version
  result.value = null
  error.value = ''
  busy.value = true
  try {
    const payload = buildPurchaseConfirmationPayload(form, acknowledged.value, observedAt.value)
    const data = await requestPurchaseConfirmation(props.reportId, payload)
    if (mounted && requestVersion === version) { result.value = data; clock.value = Date.now() }
  } catch (e) {
    if (mounted && requestVersion === version) error.value = e?.name === 'TimeoutError' ? '只读复核超时，未保存或下单；请重新核对。' : e.message
  } finally {
    if (mounted) busy.value = false
  }
}

// 离开页面时清理时钟并忽略在途读取，不把旧报告结果带到新报告。
onBeforeUnmount(() => { mounted = false; version += 1; clearInterval(timer) })
</script>

<style scoped>
.confirmation-panel { container-type: inline-size; border: 1px solid #d9ecff; background: #f8fbff; padding: 16px; margin: 16px 0; border-radius: 8px; overflow-wrap: anywhere; }
.panel-heading { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
h3 { margin: 0; font-size: 16px; }
.status { background: #e3effc; color: #245891; padding: 4px 10px; border-radius: 4px; font-size: 13px; }
legend { font-weight: 600; font-size: 14px; padding: 12px 0 0; }
.confirmation-panel .boundary { margin-bottom: 0; color: #667080; font-size: 12px; }
.confirmation-panel .input-hint { color: #86540a; }
.confirmation-panel p { color: #606266; font-size: 13px; line-height: 1.7; }
fieldset { border: 0; padding: 0; margin: 0; min-width: 0; }
.form-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
@container (max-width: 610px) { .form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@container (max-width: 420px) { .form-grid { grid-template-columns: minmax(0, 1fr); } }
label { display: block; font-size: 13px; line-height: 1.7; }
select, input[type=number] { display: block; box-sizing: border-box; width: 100%; margin-top: 4px; padding: 8px; border: 1px solid #dcdfe6; border-radius: 4px; background: white; }
select:disabled, input:disabled { background: #f3f5f8; cursor: not-allowed; }
.check-line { margin: 12px 0; }
button { padding: 10px 16px; color: white; background: #2876c7; border: 0; border-radius: 4px; cursor: pointer; }
button:disabled { opacity: 0.5; cursor: not-allowed; }
.retry { margin-top: 12px; }
.preview-result { padding-top: 16px; }
article { background: white; margin: 10px 0; padding: 10px; }
</style>
