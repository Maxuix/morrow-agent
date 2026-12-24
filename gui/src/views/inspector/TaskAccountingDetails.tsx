import type { TaskAccountingSummaryWire } from '../../api/types'

export function TaskAccountingDetails({ data }: { data: TaskAccountingSummaryWire }) {
  const cost = data.reported_cost
  const incomplete = !data.inventory_complete || !data.usage_complete || cost.availability !== 'complete'
  const summaryLabel = incomplete
    ? '用量不完整 · 详情'
    : cost.amounts.length > 0
      ? `任务用量与费用（${cost.amounts.map(a => `${a.currency} ${a.amount_minor} 最小货币单位`).join('、')}）· 详情`
      : '任务用量与费用 · 详情'
  return (
    <section aria-label="任务用量与费用" className="rounded-[8px] border border-subtle p-3 text-xs text-secondary">
      <details>
        <summary className="cursor-pointer font-medium text-primary">{summaryLabel}</summary>
        <div className="mt-2 space-y-1">
          <p>模型请求 {data.observed_requests} 次 · 用量覆盖 {data.complete_usage_requests}/{data.observed_requests}{!data.inventory_complete && ' · 请求清单尚不完整'}</p>
          <p>{data.usage_complete ? '总用量' : '已知用量下界'}：{data.known_total_tokens_lower_bound === null ? '未知' : `${data.known_total_tokens_lower_bound} tokens`}</p>
          <p>根任务耗时：{data.task_wall_seconds === null ? '未知' : `${data.task_wall_seconds.toFixed(3)} 秒`}</p>
          <p>服务商报告的产品模型费用 · 覆盖 {cost.observed_requests}/{cost.expected_requests ?? '未知'}</p>
          {cost.amounts.length === 0 ? <p>费用未知</p> : cost.amounts.map(amount => <p key={`${amount.currency}:${amount.source}`}>
            {cost.availability === 'complete' ? '已知费用' : '已知费用下界'}：{amount.currency} {amount.amount_minor} 最小货币单位 · 来源 {amount.source}
          </p>)}
          <p>包含规划、重试与上下文压缩；工具、基础设施、人工及评测费用未纳入。</p>
        </div>
      </details>
    </section>
  )
}
