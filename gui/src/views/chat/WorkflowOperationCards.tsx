import type { WorkflowOperation, WorkflowRunAction } from '../../api/chat'
import { workflowStatusLabel } from '../lib/labels'

const actionLabels = {
  start: '启动', start_draft: '启动计划', apply_change: '采纳变更',
  pause: '暂停', resume: '继续', cancel: '取消', steer: '纠偏', resume_with_input: '带输入继续',
}
const impactLabels = {
  writing_nodes: '可写节点', added_node_ids: '新增节点', removed_node_ids: '移除节点',
  changed_node_ids: '修改节点', added_edges: '新增依赖', removed_edges: '移除依赖',
}
const deliveryLabels = { pending: '输入待交付', consumed: '输入已交付', expired: '目标已过期' }
const transitionalLabels: Record<string, string> = {
  blocked: '待恢复', waiting_for_provider: '等待配置模型服务', stopping: '正在取消',
}

export function WorkflowOperationCard({item, latest, busy, onDecide, onControl, onOpenRun, onOpenDraft}: {
  item: WorkflowOperation
  latest: boolean
  busy: boolean
  onDecide: (choice: 'confirm' | 'reject') => void
  onControl: (run: NonNullable<WorkflowOperation['run']>, action: WorkflowRunAction) => void
  onOpenRun: (id: string) => void
  onOpenDraft: (id: string) => void
}) {
  const run = item.run
  const pending = item.state === 'pending'
  const impact = item.plan_impact
  return <section className="chat-message" aria-label="工作流操作">
    <p className="text-sm">{actionLabels[item.action]}工作流 · {
      pending ? '待确认' : item.state === 'applied' ? '请求已接纳' : item.state === 'rejected' ? '已拒绝' : '已过期'
    }</p>
    {item.access_mode && <p>{item.access_mode === 'read' ? '只读' : '允许写入'}</p>}
    <details className="break-all text-xs text-secondary">
      <summary>技术诊断信息</summary>
      <p>{item.definition_id} · {item.target_id} · {item.target_row_version}</p>
      {item.draft_version && <p>草稿版本 · {item.draft_version}</p>}
      {item.node_run_id && <p>步骤记录 · {item.node_run_id}</p>}
      {item.segment_id && <p>执行段 · {item.segment_id}</p>}
    </details>
    {item.task && <details open>
      <summary>任务原文与约束</summary>
      <p className="whitespace-pre-wrap">{item.task.objective}</p>
      {[...item.task.scope, ...item.task.constraints].map((line, index) =>
        <p key={index} className="whitespace-pre-wrap">{line}</p>)}
    </details>}
    {pending && impact && Object.entries(impactLabels).map(([key, label]) => {
      const values = impact[key as keyof typeof impact]
      return values.length > 0 && <p key={key} className="text-xs text-secondary">
        {label} · {values.map(value => typeof value === 'string' ? value : value.join(' → ')).join('、')}
      </p>
    })}
    {item.input_preview && <details>
      <summary>输入原文</summary>
      <p className="whitespace-pre-wrap">{item.input_preview}</p>
    </details>}
    {item.input_delivery && <p role="status">{deliveryLabels[item.input_delivery]}</p>}
    {pending && item.admission_status === 'requires_recheck' && <p className="text-xs text-secondary">确认时将重新核对草稿准入。</p>}
    {item.message && <p role="status">{item.message}</p>}
    {item.draft_version !== undefined && <button type="button" className="editor-button"
      onClick={() => onOpenDraft(item.target_id)}>查看草稿</button>}
    {pending && <div className="flex flex-wrap gap-2">
      <button type="button" className="editor-button" disabled={busy}
        onClick={() => onDecide('confirm')}>
        确认{actionLabels[item.action]}
      </button>
      <button type="button" className="editor-button" disabled={busy}
        onClick={() => onDecide('reject')}>拒绝</button>
    </div>}
    {run && <div className="flex flex-wrap gap-2">
      <span>{transitionalLabels[run.status] ?? workflowStatusLabel(run.status)}</span>
      <button type="button" className="editor-button" onClick={() => onOpenRun(run.workflow_run_id)}>运行详情</button>
      {item.successor_run_id && <button type="button" className="editor-button"
        onClick={() => onOpenRun(item.successor_run_id!)}>查看后继运行</button>}
      {latest && run.allowed_actions.map(action =>
        <button type="button" key={action} className="editor-button" disabled={busy}
          aria-label={`${actionLabels[action]}工作流 ${run.workflow_run_id} 版本 ${run.row_version}`}
          onClick={() => onControl(run, action)}>
          {actionLabels[action]}
        </button>)}
    </div>}
  </section>
}
