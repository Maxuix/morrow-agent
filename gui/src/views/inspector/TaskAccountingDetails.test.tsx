import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { TaskAccountingSummaryWire } from '../../api/types'
import { TaskAccountingDetails } from './TaskAccountingDetails'

describe('TaskAccountingDetails', () => {
  const data: TaskAccountingSummaryWire = {
    schema_version: 1, root_task_run_id: 'task_one', inventory_complete: false,
    observed_requests: 2, complete_usage_requests: 1, usage_complete: false,
    known_total_tokens_lower_bound: 12, requests_by_purpose: { agent: 1, planning: 1 },
    task_wall_seconds: null, cost_scope: 'product_model', excluded_cost_scopes: [],
    reported_cost: { schema_version: 1, availability: 'partial', observed_requests: 1,
      expected_requests: null, amounts: [{ currency: 'USD', source: 'provider', amount_minor: 3, observed_requests: 1 }] },
  }
  it('shows lower bounds, unknown time and scope inside collapsed incomplete details without fabricating totals', () => {
    const html = renderToStaticMarkup(<TaskAccountingDetails data={data} />)
    expect(html).toContain('<details>')
    expect(html).toContain('用量不完整 · 详情')
    expect(html).toContain('已知用量下界')
    expect(html).toContain('已知费用下界')
    expect(html).toContain('USD 3 最小货币单位')
    expect(html).toContain('根任务耗时：未知')
    expect(html).toContain('工具、基础设施、人工及评测费用未纳入')
    expect(html).not.toContain('0.00')
  })
  it('keeps unavailable costs unknown', () => {
    const html = renderToStaticMarkup(<TaskAccountingDetails data={{ ...data, reported_cost: { ...data.reported_cost, availability: 'unavailable', observed_requests: 0, amounts: [] } }} />)
    expect(html).toContain('用量不完整 · 详情')
    expect(html).toContain('费用未知')
  })
})
