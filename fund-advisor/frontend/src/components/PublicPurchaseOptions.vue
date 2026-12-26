<template>
  <el-card shadow="never" class="public-options">
    <div class="query-header">
      <strong>持仓与扩展观察</strong>
      <el-button :loading="loading" @click="$emit('query')">查询费率与近期表现</el-button>
    </div>
    <p>按需查询天天基金的公开数据。含费支出每天最多 20 元，每月最多 200 元。观察对象不计入持仓，不占预算。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="!items.length">点击查询后显示公开线索；未查到或字段不完整时保持“未知”，不会沿用旧费率。</p>
    <div v-if="items.length" class="option-grid">
    <section v-for="item in items" :key="item.fund_code" class="public-item" :class="{ held: item.is_holding }">
      <div class="option-kind">{{ item.is_holding ? '当前持有' : '观察 · ' + (item.group || '未分类') }} · {{ item.fund_code }}</div>
      <strong>{{ item.fund_name || item.fund_code }}</strong>
      <p v-if="item.note">{{ item.note }}</p>
      <p v-if="item.metrics?.status === 'ok'" class="metrics">
        近20个净值日累计 {{ item.metrics.return_20_pct }}% · 最大回撤 {{ item.metrics.drawdown_20_pct }}%<br>净值截至 {{ item.metrics.as_of }}
      </p>
      <p v-else>近期表现暂缺，未以零代替。</p>
      <p>公开状态：{{ statusLabel(item.purchase_status) }} · 账户资格及剩余额度：未核验</p>
      <p>公开小额申购费率：{{ feeLabel(item.subscription_fee_rate_pct) }} · 起购额：{{ formatRmb(item.min_purchase_rmb) }}</p>
      <p v-if="item.public_daily_limit_rmb != null">公开单日限额 {{ formatRmb(item.public_daily_limit_rmb) }}</p>
      <p v-if="item.fee_example" class="example">仅作费用示例 · 假设付款 {{ formatRmb(item.fee_example.gross_payment_rmb) }}，申购费约 {{ formatRmb(item.fee_example.estimated_fee_rmb) }}，净投入约 {{ formatRmb(item.fee_example.estimated_net_investment_rmb) }}。</p>
      <p>查询时间 {{ item.observed_at || '未取得' }}</p>
      <p v-if="item.error_kind">部分信息未能可靠取得，请以平台下单确认页为准。</p>
      <a :href="publicSourceUrl(item.fund_code)" target="_blank" rel="noopener noreferrer">查看公开来源（非下单入口）</a>
    </section>
    </div>
    <p>这里只比较公开申购费，不是持有期总费用排名；暂停申购不自动改为预约，也不自动推荐另一只基金。</p>
  </el-card>
</template>

<script setup>
import { formatRmb, publicSourceUrl, publicStatusLabel as statusLabel, publicFeeLabel as feeLabel } from '../utils/purchaseChannel.js'

defineProps({ items: { type: Array, default: () => [] }, loading: Boolean, error: String })
defineEmits(['query'])
</script>

<style scoped>
.public-options { margin-bottom: 16px; overflow-wrap: anywhere; }
.query-header { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.public-options p { color: #606266; font-size: 13px; line-height: 1.7; }
.option-grid { display:grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,290px),1fr)); gap:12px; }
.public-item { border: 1px solid #dfe6ee; border-radius: 10px; padding: 16px; }
.public-item.held { background: #f4f9ff; border-color: #b6d8fa; }
.option-kind { font-size: 12px; color: #38617d; margin-bottom: 8px; }
.public-item .metrics { color: #173953; font-weight: 600; }
.public-item .example { background: #f2f4f6; color: #34495e; padding: 8px; border-radius: 5px; }
.public-item a { color: #2876c7; font-size: 13px; }
</style>
