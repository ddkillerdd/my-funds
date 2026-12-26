import test from 'node:test'
import assert from 'node:assert/strict'
import { queryPublicPurchaseOptions, publicSourceUrl } from '../src/utils/purchaseChannel.js'

// 使用模拟响应验证扩展参数、研究隔离、顺序及非法链接防护。
test('只读观察池保留持仓优先，禁止异常建议混入', async () => {
  const rows = [
    { fund_code: '007466' }, { fund_code: '013308', is_holding: true },
    { fund_code: '000217', payment_rmb: 10 }, { fund_code: '999888' },
    { fund_code: '016453', overlap: true }, { fund_code: '007170', is_trade_instruction: true },
  ]
  const response = await queryPublicPurchaseOptions(async (url, opts) => {
    assert.equal(url, '/api/advisor/purchase-options/public?include_research=true')
    assert.equal(opts.method, 'GET')
    return { ok: true, json: async () => ({ readonly: true, account_verified: false,
      items: rows.map(row => ({ ...row, evidence_scope: 'public_only' })) }) }
  }, true)
  assert.deepEqual(response.map(row => row.fund_code), ['013308', '007466', '016453'])
  assert.equal(publicSourceUrl('007466'), 'https://fundf10.eastmoney.com/jjfl_007466.html')
})
