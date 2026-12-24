import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { ApiClient } from '../../api/client'
import type { ReplanViewWire, WorkflowRunWire } from '../../api/types'
import { commandId } from '../lib/editor'
import { RISK_REASON_LABELS } from '../lib/labels'
import { buildPlanGraph, buildPlanLayout } from '../lib/planGraph'
import { WorkflowCanvas } from './WorkflowCanvas'

const reasons: Record<string, string> = {
  approval_only: '当前策略要求批准', approval_required: '涉及权限或约束变更，需要批准',
  low_risk_policy: '根据低风险自动重规划策略应用', user_approved: '用户已批准',
  user_rejected: '用户已拒绝，运行保持暂停，可继续原计划', stale_base: '基线已变化，请重新生成提案或手工编辑',
  compile_failed: '编译未通过，请手工修正', future_only_validation_failed: '提案试图修改已执行节点',
}

const statuses = { pending: '待批准提案', applied: '已应用', rejected: '已拒绝', conflict: '基线冲突', invalid: '提案无效' }
const extraRisks: Record<string, string> = {
  role_added: '新增执行角色',
  explicit_constraint_removed: '移除显式任务约束', task_scope_changed: '改变任务范围',
  unclassified_change: '无法确定风险的变化',
}

export function ReplanReview({ view, paused, stale = false, busy, decide, onEdit }: {
  view: ReplanViewWire; paused: boolean; stale?: boolean; busy: boolean; decide: (approved: boolean) => void; onEdit?: () => void
}) {
  const p = view.proposal
  const [inspect, setInspect] = useState(false)
  const [current, setCurrent] = useState(false)
  const [selectedNode, setSelectedNode] = useState<string | null>(null)
  const source = current ? view.before : view.after
  const node = source.nodes?.find(item => item.node_id === selectedNode)
  const layout = useMemo(
    () => inspect && source.nodes ? buildPlanLayout(buildPlanGraph(source, null, [])) : null,
    [inspect, source],
  )
  return <article className="rounded-[10px] border border-subtle p-3 text-xs">
    <h4 className="font-medium">{p.auto_applied ? '已自动应用' : stale && p.status === 'pending' ? '基线已变化' : statuses[p.status]} · {p.risk_level === 'low' ? '低风险' : '需升级审批'}</h4>
    <p className="text-secondary">{stale && p.status === 'pending' ? '此提案基于旧运行状态；请拒绝后重新生成，或手工编辑当前运行。' : reasons[p.disposition_reason] ?? p.disposition_reason}</p>
    <details><summary className="cursor-pointer">技术诊断信息</summary>
      <p className="break-all">{p.proposal_id} · {p.policy_id} v{p.policy_revision}</p>
    </details>
    {p.risk_reasons.length > 0 && <ul className="my-2 list-inside list-disc">{p.risk_reasons.map(reason => <li key={reason} title={reason}>{RISK_REASON_LABELS[reason] ?? extraRisks[reason] ?? reason}</li>)}</ul>}
    <p>修改节点：{view.diff.changed_node_ids.join(', ') || '无'}；新增：{view.diff.added_node_ids.join(', ') || '无'}；删除：{view.diff.removed_node_ids.join(', ') || '无'}</p>
    <details name="run-plan-diff" className="my-2" onToggle={event => setInspect(event.currentTarget.open)}>
      <summary className="cursor-pointer">查看计划差异</summary>
      <p>{view.before.name} → {view.after.name}</p>
      {inspect && layout && <>
        <div className="flex flex-wrap gap-2 py-2">
          <button type="button" className="editor-button" aria-pressed={current} onClick={() => setCurrent(true)}>原计划</button>
          <button type="button" className="editor-button" aria-pressed={!current} onClick={() => setCurrent(false)}>修改后</button>
        </div>
        <WorkflowCanvas mode="plan" nodes={layout.nodes} edges={layout.edges} selectedNodeId={selectedNode}
          onSelectNode={setSelectedNode} ariaLabel={current ? '原计划流程图' : '修改后流程图'}/>
        {node && <section className="flex flex-col gap-1 p-2" aria-label="步骤详情">
          <p>{node.task_contract.objective}</p>
          <p>{node.access_mode === 'write' ? '允许修改工作区' : '只读访问'}</p>
          {node.task_contract.scope.map((item, index) => <p key={`${index}:${item}`}>{item}</p>)}
          {node.task_contract.constraints.map((item, index) => <p key={`${index}:${item}`}>{item}</p>)}
          <p>输入 · {node.input_bindings.map(input => input.input_name).join('、') || '无'}</p>
          <p>交付 · {node.output_contracts.map(output => `${output.slot}（${output.kind}）`).join('、') || '无'}</p>
          {!current && p.patch?.node_models?.[node.node_id] && <p>
            模型 · {p.patch.node_models[node.node_id]?.model_id}
          </p>}
        </section>}
        {view.diff.budget_changed && <p>执行限制已调整。请求上限 {source.default_budget.max_agent_generation_requests ?? '不限'}。</p>}
        {view.diff.required_outputs_changed && <p>最终交付 · {source.required_outputs.map(output => output.output_slot).join('、')}</p>}
        {view.diff.added_edges?.length > 0 && <p>新增依赖 · {view.diff.added_edges.join('、')}</p>}
        {view.diff.removed_edges?.length > 0 && <p>移除依赖 · {view.diff.removed_edges.join('、')}</p>}
      </>}
    </details>
    {p.child_run_id && <p className="font-mono">后续运行：{p.child_run_id}</p>}
    {p.decided_at && <p>{p.decided_by} · {p.decided_at}</p>}
    {p.status === 'pending' && <div className="flex items-center gap-3">
      <button disabled={busy || !paused || stale} onClick={() => decide(true)} className="rounded border border-subtle px-3 py-1 disabled:opacity-40">批准并应用</button>
      {onEdit && !stale && <button disabled={busy} onClick={onEdit} className="editor-button">编辑这份计划</button>}
      <button disabled={busy} onClick={() => decide(false)} className="rounded border border-subtle px-3 py-1 disabled:opacity-40">拒绝</button>
      {!paused && !stale && <span>须完成暂停与恢复后才能应用</span>}
    </div>}
  </article>
}

export function RunPlanRevisions({
  client,
  run,
  active = true,
  onToggle,
  applyAvailable = true,
  onEditProposal,
  onProposalApplied,
}: {
  client: ApiClient
  run: WorkflowRunWire
  active?: boolean
  onToggle?: (open: boolean) => void
  applyAvailable?: boolean
  onEditProposal?: (view: ReplanViewWire) => void
  onProposalApplied?: () => void
}) {
  const [open, setOpen] = useState(false)
  const [views, setViews] = useState<ReplanViewWire[]>([])
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(false)
  const runId = run.workflow_run_id
  const runIdRef = useRef(runId)
  const activeRef = useRef(active)
  const generationRef = useRef(0)
  const mountedRef = useRef(true)

  runIdRef.current = runId
  activeRef.current = active

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      generationRef.current += 1
    }
  }, [])

  const isCurrent = useCallback(
    (generation: number, targetRunId: string) =>
      mountedRef.current &&
      activeRef.current &&
      generationRef.current === generation &&
      runIdRef.current === targetRunId,
    [],
  )

  const loadReplans = useCallback(
    async (targetRunId: string, generation: number) => {
      setLoading(true)
      try {
        const result = await client.listReplans(targetRunId)
        if (!isCurrent(generation, targetRunId)) return
        setViews(result)
        setError(null)
      } catch {
        if (!isCurrent(generation, targetRunId)) return
        setError('重规划记录读取失败，请刷新重试')
      } finally {
        if (isCurrent(generation, targetRunId)) {
          setLoading(false)
        }
      }
    },
    [client, isCurrent],
  )

  useEffect(() => {
    generationRef.current += 1
    setViews([])
    setError(null)
    setBusy(false)
    setLoading(false)
  }, [client, runId])

  useEffect(() => {
    if (!active || !open) {
      generationRef.current += 1
      setBusy(false)
      setLoading(false)
      return
    }
    const generation = ++generationRef.current
    void loadReplans(runId, generation)
    return () => {
      generationRef.current += 1
    }
  }, [active, client, loadReplans, open, runId])

  const checkUpdates = async () => {
    if (!active || busy) return
    const targetRunId = runId
    const generation = ++generationRef.current
    setLoading(false)
    setBusy(true)
    setError(null)
    try {
      await client.processReplans(targetRunId, commandId('replan_process'))
      if (!isCurrent(generation, targetRunId)) return
      const result = await client.listReplans(targetRunId)
      if (!isCurrent(generation, targetRunId)) return
      setViews(result)
      setError(null)
    } catch (err) {
      if (!isCurrent(generation, targetRunId)) return
      setError(err instanceof Error && err.message ? err.message : '重规划记录读取失败，请刷新重试')
    } finally {
      if (isCurrent(generation, targetRunId)) {
        setBusy(false)
      }
    }
  }

  const decide = async (view: ReplanViewWire, approved: boolean) => {
    if (!active || busy) return
    const targetRunId = runId
    const generation = ++generationRef.current
    setLoading(false)
    setBusy(true)
    setError(null)
    try {
      const result = await client.decideReplan(
        view.proposal.proposal_id,
        approved,
        view.proposal.row_version,
        commandId('replan'),
      )
      if (mountedRef.current && runIdRef.current === targetRunId && result.proposal.status === 'applied') {
        onProposalApplied?.()
      }
      if (!isCurrent(generation, targetRunId)) return
      setViews((current) =>
        current.map((item) =>
          item.proposal.proposal_id === result.proposal.proposal_id ? result : item,
        ),
      )
      try {
        const refreshed = await client.listReplans(targetRunId)
        if (!isCurrent(generation, targetRunId)) return
        setViews(refreshed)
      } catch {
        if (!isCurrent(generation, targetRunId)) return
        setError('重规划记录读取失败，请刷新重试')
      }
    } catch {
      if (!isCurrent(generation, targetRunId)) return
      setError('操作未完成。请刷新记录；陈旧基线或未解决的恢复状态不能应用。')
    } finally {
      if (isCurrent(generation, targetRunId)) {
        setBusy(false)
      }
    }
  }

  return (
    <section className="min-h-0 overflow-y-auto px-4 py-2" aria-label="计划调整记录">
      <details
        open={open}
        onToggle={(event) => {
          setOpen(event.currentTarget.open)
          onToggle?.(event.currentTarget.open)
        }}
      >
        <summary className="cursor-pointer text-xs text-secondary">检查计划调整</summary>
        {open && <div className="mt-2 flex flex-col gap-2">
          <div className="flex items-center gap-2">
            <button
              type="button"
              className="editor-button"
              disabled={busy}
              onClick={() => {
                void checkUpdates()
              }}
            >
              检查更新
            </button>
            {loading && <span className="text-xs text-secondary">加载中…</span>}
          </div>
          {error && (
            <p role="alert" className="text-xs text-failed">
              {error}
            </p>
          )}
          {views.length > 0 && <h3 className="text-sm font-medium">计划调整</h3>}
          {views.map((view) => (
            <ReplanReview
              key={view.proposal.proposal_id}
              view={view}
              paused={run.status === 'paused' && applyAvailable}
              stale={
                view.proposal.patch.expected_parent_row_version !== run.row_version ||
                view.proposal.patch.base_workflow_revision_id !== run.workflow_revision_id
              }
              busy={busy}
              onEdit={onEditProposal ? () => {
                setOpen(false)
                onToggle?.(false)
                onEditProposal(view)
              } : undefined}
              decide={(approved) => {
                void decide(view, approved)
              }}
            />
          ))}
        </div>}
      </details>
    </section>
  )
}
