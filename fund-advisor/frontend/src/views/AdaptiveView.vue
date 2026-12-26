<template>
  <div class="adaptive-view">
    <h2 class="page-title">自适应优化 · Walk-Forward 参数自学习</h2>
    <el-alert
      title="这里只比较历史表现。通过校验后仍需你确认，采纳才会影响后续报告。旧版待选参数需要重新验证。"
      type="info"
      :closable="false"
      show-icon
      style="margin-bottom: 16px"
    />

    <!-- 判读对照表: 人话翻译每个数字 -->
    <el-card shadow="never" class="guide-card">
      <template #header>
        <div class="card-header">
          <span>如何读懂验证结果</span>
          <el-link type="primary" @click="guideOpen = !guideOpen">{{ guideOpen ? '收起 ▲' : '展开 ▼' }}</el-link>
        </div>
      </template>
      <div v-if="guideOpen" class="guide">
        <p class="guide-head">先用较早的数据选参数，再用未参与选择的数据比较表现。历史测试不能保证未来盈利。</p>
        <table class="guide-table">
          <thead>
            <tr><th>检查项</th><th>含义</th><th>通过条件</th><th>限制</th></tr>
          </thead>
          <tbody>
            <tr>
              <td><b>① 校验：通过/未通过</b></td>
              <td>按共同净值日期切分</td>
              <td class="ok">训练至少 250 天，验证至少 100 天</td>
              <td class="no">缺少有效对照时不可采纳</td>
            </tr>
            <tr>
              <td><b>② 超额 + 相对增益</b></td>
              <td>与持有不动、同类默认参数分别比较</td>
              <td class="ok">同时跑赢两者</td>
              <td class="no">跑赢对照仍可能亏损</td>
            </tr>
            <tr>
              <td><b>③ 回撤</b></td>
              <td>验证期间从高点到低点的最大跌幅</td>
              <td class="ok">低、中波动 ≤15%，高波动 ≤25%</td>
              <td class="no">未来跌幅可能更大</td>
            </tr>
            <tr>
              <td><b>④ 夏普</b></td>
              <td>衡量承担波动后获得的回报</td>
              <td>辅助参考，须有有效数值</td>
              <td>单独看夏普无法判断是否值得采纳</td>
            </tr>
          </tbody>
        </table>
        <p class="guide-tip">回测没有完整模拟你的实际费用、赎回到账时间和账户限购。是否采纳由你决定，采纳后从下次报告起生效。</p>
      </div>
    </el-card>

    <!-- 发起优化 -->
    <el-card shadow="never" class="option-card">
      <div class="fetch-row">
        <span class="label">发起一次 WFA 优化：</span>
        <el-select
          v-model="participants"
          multiple
          filterable
          collapse-tags
          collapse-tags-tooltip
          placeholder="选基金(留空=主库全部)"
          style="width: 420px"
        >
          <el-option
            v-for="f in fundOptions"
            :key="f.fund_code"
            :value="f.fund_code"
            :label="`${f.fund_code} ${f.fund_name}`"
          />
        </el-select>
        <el-select v-model="lookback" style="width: 200px" class="lookback-sel">
          <el-option :value="400" label="回看 400 交易日" />
          <el-option :value="600" label="回看 600 个净值日" />
          <el-option :value="850" label="回看 850 交易日" />
          <el-option :value="1200" label="回看 1200 交易日" />
        </el-select>
        <el-button type="primary" :loading="running" @click="startOptimize">
          {{ running ? '优化中...' : '开始优化' }}
        </el-button>
      </div>

      <div v-if="running" style="margin-top: 12px">
        <el-progress :percentage="taskProgress" :stroke-width="14" striped />
        <div class="task-progress-text">{{ taskProgressText }}</div>
      </div>
    </el-card>

    <!-- 当前生效参数 -->
    <el-card shadow="never" style="margin-bottom: 16px">
      <template #header>
        <div class="card-header">
          <span>当前实战生效参数（分析师报告采用）</span>
          <el-button
            v-if="overrides.length"
            type="danger"
            plain
            size="small"
            @click="resetOverride"
          >全部回退保守默认</el-button>
        </div>
      </template>
      <el-empty v-if="!overrides.length" description="暂无自定义生效参数，各基金使用对应风险类别的保守默认" :image-size="60" />
      <el-table v-else :data="overrides" size="small">
        <el-table-column prop="risk_class" label="风险类别" width="120">
          <template #default="{ row }">
            <el-tag :type="riskTagType(row.risk_class)">{{ riskLabel(row.risk_class) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="target_vol" label="target_vol" width="120" />
        <el-table-column prop="friction_band_pp" label="friction" width="120" />
        <el-table-column prop="source" label="来源" width="110" />
        <el-table-column prop="note" label="备注" />
      </el-table>
    </el-card>

    <!-- 推荐列表 -->
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span>历史推荐</span>
          <div>
            <el-radio-group v-model="statusFilter" size="small" @change="loadProposals">
              <el-radio-button value="">全部</el-radio-button>
              <el-radio-button value="pending">待确认</el-radio-button>
              <el-radio-button value="approved">已采纳</el-radio-button>
              <el-radio-button value="rejected">已否决</el-radio-button>
            </el-radio-group>
          </div>
        </div>
      </template>

      <el-empty v-if="!proposals.length" description="还没有推荐，点击上方『开始优化』" :image-size="80" />
      <el-table v-else :data="proposals" size="small" style="width: 100%">
        <el-table-column label="风险类别" width="110">
          <template #default="{ row }">
            <el-tag :type="riskTagType(row.risk_class)">{{ riskLabel(row.risk_class) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="推荐参数" width="150">
          <template #default="{ row }">
            <span :class="{ 'rec-dim': !row.passed }">
              vol={{ row.target_vol }} / fr={{ row.friction_band_pp }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="保守默认" width="130">
          <template #default="{ row }">
            vol={{ row.default_target_vol }} / fr={{ row.default_friction_band_pp }}
          </template>
        </el-table-column>
        <el-table-column label="样本外证据" min-width="220">
          <template #default="{ row }">
            <div v-if="!row.passed" class="evid">{{ row.reasons?.join('；') || '有效证据不足' }}</div>
            <div v-else class="evid">
              <span>超额 <b>{{ fmtSign(row.avg_test_excess_pct) }}%</b></span>
              <span>回撤 <b>{{ (row.best_max_drawdown * 100).toFixed(1) }}%</b></span>
              <span>夏普 <b>{{ (row.best_wfe || 0).toFixed(2) }}</b></span>
              <span class="evid-days">(训练{{ row.train_days }} / 测试{{ row.test_days }}天)</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="校验" width="90">
          <template #default="{ row }">
            <el-tag v-if="row.passed" type="success" size="small">{{ row.status === 'pending' ? '通过' : '当时通过' }}</el-tag>
            <el-tooltip v-else :content="(row.reasons || []).join('；')">
              <el-tag type="warning" size="small">未通过</el-tag>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="statusTag(row.status)" size="small">{{ statusLabel(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="190">
          <template #default="{ row }">
            <template v-if="row.status === 'pending'">
              <el-button
                type="success"
                size="small"
                :disabled="!row.passed || row.can_approve !== true"
                @click="doApprove(row)"
              >采纳</el-button>
              <el-button type="warning" size="small" plain @click="doReject(row)">否决</el-button>
            </template>
            <span v-else-if="row.status === 'approved'" class="op-muted">已采纳</span>
            <span v-else class="op-muted">已否决</span>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  getSimulatorFunds,
  runAdaptiveOptimize,
  getAdaptiveTask,
  getAdaptiveProposals,
  approveAdaptiveProposal,
  rejectAdaptiveProposal,
  getAdaptiveOverrides,
  resetAdaptiveOverride,
} from '../api'

const fundOptions = ref([])
const participants = ref([])
const lookback = ref(600)

const overrides = ref([])
const proposals = ref([])
const statusFilter = ref('')

// 异步任务轮询
const running = ref(false)
const taskProgress = ref(0)
const taskProgressText = ref('')
const guideOpen = ref(true)

async function loadFunds() {
  try {
    const resp = await getSimulatorFunds()
    fundOptions.value = resp || []
  } catch (e) {
    console.error('load funds failed', e)
  }
}

async function loadOverrides() {
  try {
    const resp = await getAdaptiveOverrides()
    overrides.value = resp || []
  } catch (e) {
    console.error('load overrides failed', e)
  }
}

async function loadProposals() {
  try {
    const resp = await getAdaptiveProposals(statusFilter.value || undefined)
    proposals.value = resp || []
  } catch (e) {
    console.error('load proposals failed', e)
  }
}

async function startOptimize() {
  const params = { lookback_days: lookback.value }
  if (participants.value.length) params.fund_codes = participants.value
  try {
    const resp = await runAdaptiveOptimize(params)
    const taskId = resp.task_id
    if (!taskId) throw new Error('未返回任务ID')
    running.value = true
    taskProgress.value = 5
    taskProgressText.value = '任务已排队...'
    ElMessage.success('优化任务已启动，正在后台计算')
    pollTask(taskId)
  } catch (e) {
    ElMessage.error('发起失败：' + (e?.response?.data?.detail || e.message))
  }
}

function pollTask(taskId) {
  const timer = setInterval(async () => {
    try {
      const resp = await getAdaptiveTask(taskId)
      const st = resp
      if (!st || !st.status) { clearInterval(timer); running.value = false; return }
      taskProgressText.value = st.progress || ''
      taskProgress.value = st.status === 'done' ? 100 : (st.status === 'error' ? -1 : Math.min(90, taskProgress.value + 15))
      if (st.status === 'done') {
        clearInterval(timer)
        running.value = false
        taskProgress.value = 100
        ElMessage.success('优化完成')
        loadProposals()
        loadOverrides()
      } else if (st.status === 'error') {
        clearInterval(timer)
        running.value = false
        taskProgressText.value = '任务失败：' + (st.error || '未知错误')
        ElMessage.error('优化失败：' + (st.error || '未知错误'))
      }
    } catch (e) {
      clearInterval(timer)
      running.value = false
      console.error('poll failed', e)
    }
  }, 3000)
}

async function doApprove(row) {
  if (!row.passed || row.can_approve !== true || row.status !== 'pending') return
  try {
    await ElMessageBox.confirm(
      `确认采纳参数 vol=${row.target_vol} / fr=${row.friction_band_pp} 应用于「${riskLabel(row.risk_class)}」类实战报告？`,
      '采纳确认',
      { type: 'warning', confirmButtonText: '确认采纳', cancelButtonText: '取消' },
    )
  } catch { return }
  try {
    await approveAdaptiveProposal(row.id, '前端采纳')
    ElMessage.success('已采纳并写入实战生效参数')
    loadProposals(); loadOverrides()
  } catch (e) {
    ElMessage.error('采纳失败：' + (e?.response?.data?.detail || e.message))
  }
}

async function doReject(row) {
  try {
    await ElMessageBox.confirm(`确认否决该推荐(proposal#${row.id})？`, '否决', { type: 'info' })
  } catch { return }
  try {
    await rejectAdaptiveProposal(row.id, '前端否决')
    ElMessage.success('已否决')
    loadProposals()
  } catch (e) {
    ElMessage.error('否决失败：' + (e?.response?.data?.detail || e.message))
  }
}

async function resetOverride() {
  try {
    await ElMessageBox.confirm('确认回退所有类别的实战参数到保守默认？', '回退确认', { type: 'warning' })
  } catch { return }
  const resp = await getAdaptiveOverrides()
  const list = resp || []
  for (const o of list) {
    try {
      await resetAdaptiveOverride(o.risk_class)
    } catch (e) { console.error(e) }
  }
  loadOverrides()
}

const fmtSign = (v) => (v > 0 ? '+' : '') + Number(v || 0).toFixed(2)
const riskLabel = (c) => ({ low: '低波动', medium: '中波动', high: '高波动' }[c] || c)
const riskTagType = (c) => ({ low: 'success', medium: 'warning', high: 'danger' }[c] || 'info')
const statusLabel = (s) => ({ pending: '待确认', approved: '已采纳', rejected: '已否决' }[s] || s)
const statusTag = (s) => ({ pending: 'primary', approved: 'success', rejected: 'info' }[s] || 'info')

onMounted(() => {
  loadFunds(); loadProposals(); loadOverrides()
})
</script>

<style scoped>
.adaptive-view { padding: 4px; }
.page-title { margin-top: 0; }
.option-card { margin-bottom: 16px; }
.guide-card { margin-bottom: 16px; }
.guide { font-size: 13px; color: #303133; }
.guide-head { margin: 0 0 8px; }
.guide-table { width: 100%; border-collapse: collapse; }
.guide-table th, .guide-table td { border: 1px solid #e4e7ed; padding: 7px 10px; text-align: left; vertical-align: top; }
.guide-table th { background: #f5f7fa; font-weight: 600; }
.guide-table .ok { color: #67c23a; font-weight: 600; }
.guide-table .no { color: #f56c6c; font-weight: 600; }
.guide-tip { margin-top: 10px; color: #606266; line-height: 1.7; }
.fetch-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.label { color: #606266; font-size: 14px; }
.lookback-sel { margin-left: 4px; }
.task-progress-text { margin-top: 6px; color: #909399; font-size: 12px; }
.card-header { display: flex; align-items: center; justify-content: space-between; }
.evid { display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; color: #606266; }
.guide { overflow-x: auto; }
.guide-table { min-width: 560px; }
.fetch-row > * { max-width: 100%; }
.card-header { flex-wrap: wrap; gap: 8px; }
.card-header :deep(.el-radio-button__inner) { padding: 6px 8px; }
.evid b { color: #303133; }
.evid-days { color: #b0b3b8; }
.rec-dim { color: #909399; text-decoration: line-through; }
.op-muted { color: #b0b3b8; font-size: 12px; }
</style>
