import type { DirtyGuard } from '../state/navigation'
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import type { ApiClient } from '../api/client'
import type { SyncStore } from '../state/sync'
import { useRunView } from '../state/runView'
import type {
  PlanningUsageWire,
  SessionOwnershipWire,
  TaskPlanCandidateWire,
  TaskPlanDraftDetailWire,
  TaskPlanDraftOptionWire,
  TaskPlanFrozenPlanWire,
  TaskPlanViewWire,
  WorkflowDraftDiagnosticWire,
} from '../api/types'
import type { TaskPlanStore } from '../state/taskPlan'
import {
  blockerText,
  latestOperation,
  planningDiagnosticText,
  taskPlanPhase,
  taskPlanPhaseLabel,
  taskPlanStatusHint,
} from './lib/taskPlan'
import { buildGraphLayout, isDirectRun, parseRevision } from './lib/graph'
import { WORKFLOW_STATUS_LABELS, shortId } from './lib/labels'
import { nodeStatusText } from './lib/execution'
import { DirectNodeCard } from './DirectNodeCard'
import { DraftPlanReview } from './DraftPlanReview'
import { RunGraph } from './RunGraph'

/**
 * Right-side task-plan panel: the single Chat surface for generate → review →
 * edit → explicitly start → run status. The current plan review (draft graph
 * + node editor) is the main view; during execution without a pending
 * modification candidate the frozen run topology leads instead, with node
 * status overlaid. All facts come from the server projection; the panel never
 * fabricates DAG or run state.
 */
export function TaskPlanPanel({
  store,
  client,
  syncStore,
  connection,
  showRun,
  embedded = false,
  onPreferRun,
  onReturnToRoot,
  active = true,
  selectedRunId,
  selectedNodeId,
  onSelectNode,
  registerGuard,
  hasRunReview = false,
}: {
  embedded?: boolean
  hasRunReview?: boolean
  store: TaskPlanStore
  client: ApiClient
  syncStore: SyncStore
  connection: string
  /** Frozen-run topology leads the panel (scenario rules resolved by the caller). */
  showRun: boolean
  onPreferRun: (preferRun: boolean) => void
  onReturnToRoot?: (() => void) | null
  /** Inactive Inspector tabs stay mounted but must not start run-view reads. */
  active?: boolean
  /** Shared workflow_run_id from PlanWorkflowInspector; defaults to view.run. */
  selectedRunId?: string | null
  /** Shared per-run node selection driven with WorkflowPanel. */
  selectedNodeId?: string | null
  onSelectNode?: (nodeId: string | null) => void
  registerGuard?: (guard: DirtyGuard) => () => void
}) {
  const state = useSyncExternalStore(store.subscribe, store.getState)
  const { view: sessionView } = state
  const currentPlanRunId = sessionView?.run?.workflow_run_id ?? null
  const viewingOtherRun =
    showRun && selectedRunId != null && currentPlanRunId !== null && selectedRunId !== currentPlanRunId
  const view = viewingOtherRun ? null : sessionView
  const repairRun = view?.allowed_actions.includes('repair') ? view.run : null
  const phase = taskPlanPhase(view)
  const operation = view === null ? null : latestOperation(view)
  // After a reconnect, reconcile once from the authoritative view; the event
  // tail then resumes at the current sequence.
  const previousConnection = useRef(connection)
  useEffect(() => {
    if (!active) return
    if (previousConnection.current !== 'live' && connection === 'live') void store.refresh()
    previousConnection.current = connection
  }, [active, connection, store])

  const draftDiagnostics: WorkflowDraftDiagnosticWire[] = view?.draft?.draft.diagnostics ?? []
  const effectiveRunId = selectedRunId !== undefined ? selectedRunId : currentPlanRunId
  const { view: rawRunView, error: runViewError, retry: retryRunView } = useRunView(
    client,
    syncStore,
    effectiveRunId,
    active && showRun,
  )
  const runView =
    rawRunView !== null && rawRunView.run.workflow_run_id === effectiveRunId ? rawRunView : null
  const showDraft = view !== null && view.draft !== null && !showRun
  const [reviewFullscreen, setReviewFullscreen] = useState(false)

  // An isolated workflow-node conversation owns no planning binding of its own:
  // it shows the owning run and the frozen plan version it was admitted with,
  // never the root session's current (possibly regenerated) draft.
  if (sessionView?.ownership?.role === 'node') {
    return (
      <section className={embedded ? 'flex flex-col' : 'flex h-full flex-col overflow-y-auto'} aria-label="任务计划">
        <h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">任务计划</h2>
        <div className="flex flex-col gap-3 px-4 pb-4 text-sm">
          {state.loadError !== null && (
            <p role="alert" className="text-xs text-failed">{state.loadError}{' '}
              <button type="button" className="editor-button" onClick={() => void store.refresh()}>重试</button>
            </p>
          )}
          <ExecutionOwnershipCard ownership={sessionView.ownership} plan={sessionView.plan} onReturnToRoot={onReturnToRoot} />
        </div>
      </section>
    )
  }
  return (
    <section className={embedded ? 'flex flex-col' : 'flex h-full flex-col overflow-y-auto'} aria-label="任务计划">
      <h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">任务计划</h2>
      <div className="flex flex-col gap-3 px-4 pb-4 text-sm">
        {state.loadError !== null && (
          <p role="alert" className="text-xs text-failed">{state.loadError}{' '}
            <button type="button" className="editor-button" onClick={() => void store.refresh()}>重试</button>
          </p>
        )}
        {!viewingOtherRun && <PlanStatusLine phase={phase} view={view} operation={operation} />}
        {phase === 'select_plan' && view?.draft_options && (
          <PlanOptions options={view.draft_options} client={client} store={store} active={active} />
        )}
        {phase === 'generating' && (
          <button type="button" className="editor-button" disabled={store.generationControlsBlocked}
            onClick={() => void store.cancelGeneration()}>
            取消生成
          </button>
        )}
        {showRun && effectiveRunId !== null && (
          <FrozenRunTopology
            active={active}
            key={effectiveRunId}
            runId={effectiveRunId}
            isLatestRun={currentPlanRunId === effectiveRunId}
            runView={runView}
            error={runViewError}
            onRetry={retryRunView}
            draftAvailable={!embedded && sessionView?.draft != null}
            onShowDraft={() => onPreferRun(false)}
            selectedNodeId={selectedNodeId}
            onSelectNode={onSelectNode}
          />
        )}
        {showDraft && view !== null && (
          <div className="flex flex-col gap-3">
            <DraftPlanReview
              active={active}
              key={view.draft?.draft.draft_id}
              store={store}
              state={state}
              registerGuard={registerGuard}
              connection={connection}
              phase={phase}
              fullscreen={reviewFullscreen}
              onToggleFullscreen={() => setReviewFullscreen((value) => !value)}
              onStarted={() => { setReviewFullscreen(false); onPreferRun(true) }}
              onShowRun={view.run === null ? undefined : () => onPreferRun(true)}
            />
          </div>
        )}
        {view !== null && view.draft === null && view.binding !== null && (
          <p className="text-xs text-secondary">当前计划还没有草稿；重新发送任务描述即可生成。</p>
        )}
        {(phase === 'error' || phase === 'invalid' || phase === 'needs_input') && (
          <p className="text-xs text-failed">
            {phase === 'error' && operation !== null
              ? planningDiagnosticText(operation.diagnostics) ||
                '计划未生成（已取消或未产出）；重新发送任务描述即可重新生成。'
              : blockerText(view?.execution.blockers ?? [])}
          </p>
        )}
        {draftDiagnostics.length > 0 && (
          <ul className="space-y-1 rounded-[8px] border border-subtle p-2 text-xs" aria-label="计划校验结果">
            {draftDiagnostics.map((item, index) => (
              <li key={index} className={item.severity === 'error' ? 'text-failed' : 'text-blocked'}>
                {item.severity === 'error' ? '错误' : '警告'} · {item.code}
                {item.node_id !== null ? ` · 节点 ${item.node_id}` : ''}：{item.message}
              </li>
            ))}
          </ul>
        )}
        {!viewingOtherRun && state.error !== null && <p role="alert" className="text-xs text-failed">{state.error}</p>}

        {connection !== 'live' && (
          <p role="status" className="text-xs text-blocked">连接中断，正在重连。</p>
        )}
        {view !== null && view.candidate !== null && view.candidate.origin === 'replan' && (
          <PlanAdjustmentCard candidate={view.candidate} />
        )}
        {view !== null && view.run !== null && (
          <details><summary className="cursor-pointer text-xs text-secondary">执行详情</summary><RunStatusCard view={view} phase={phase} /></details>
        )}
        {repairRun !== null && (
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="editor-button border-accent text-accent"
              disabled={state.busy || connection !== 'live' || repairRun.row_version == null}
              onClick={async () => {
                if (!await store.prepareRepair(repairRun)) return
                const binding = store.getState().view?.binding
                if (binding?.mode === 'repair' && binding.parent_run_id === repairRun.workflow_run_id) {
                  onPreferRun(false)
                }
              }}>生成修复计划</button>

          </div>
        )}
        {(phase === 'running' || phase === 'pausing' || (phase === 'paused' && !hasRunReview)) &&
          view?.allowed_actions.includes('change') && view.binding?.mode !== 'change' && (
            <button type="button" className="editor-button self-start border-accent text-accent"
              disabled={state.busy || connection !== 'live'}
              onClick={async () => {
                await store.prepareChange(view.run)
                if (store.getState().view?.binding?.mode === 'change') onPreferRun(false)
              }}>修改后续计划</button>
          )}
        {operation && <PlanningUsageDetails key={operation.planning_operation_id} usage={operation.usage}
          load={active ? () => client.taskPlanOperation(store.workspace, store.session, operation.planning_operation_id) : undefined}
          revision={operation.row_version} />}
      </div>
    </section>
  )
}

const PLAN_OPTION_LABELS = { initial: '初始计划', change: '变更计划', repair: '修复计划' }

function PlanOptions({ options, client, store, active }: {
  options: TaskPlanDraftOptionWire[]
  client: ApiClient
  store: TaskPlanStore
  active: boolean
}) {
  const [selected, setSelected] = useState('')
  const option = options.find(item => item.binding_id === selected)
  const draftId = option?.draft_id ?? null
  return (
    <div className="flex flex-col gap-2 text-xs">
      <label className="flex flex-col gap-1">计划候选
        <select value={option?.binding_id ?? ''} onChange={event => setSelected(event.target.value)}>
          <option value="">请选择</option>
          {options.map(item => (
            <option key={item.binding_id} value={item.binding_id}>
              {PLAN_OPTION_LABELS[item.mode]}{item.parent_run_id ? ` · ${shortId(item.parent_run_id)}` : ''}
            </option>
          ))}
        </select>
      </label>
      {option && draftId === null && <p className="text-secondary">此候选尚未生成草稿。</p>}
      {active && draftId && <PlanDraftPreview key={draftId} client={client} store={store} draftId={draftId} />}
    </div>
  )
}

export function PlanDraftPreview({ client, store, draftId }: {
  client: ApiClient
  store: TaskPlanStore
  draftId: string
}) {
  const [detail, setDetail] = useState<TaskPlanDraftDetailWire | null>(null)
  const [error, setError] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let cancelled = false
    void client.taskPlanDraftDetail(store.workspace, store.session, draftId).then(
      value => { if (!cancelled) setDetail(value) },
      () => { if (!cancelled) setError(true) },
    )
    return () => { cancelled = true }
  }, [client, store, draftId, attempt])
  if (error) return <p role="alert">候选读取失败。{' '}
    <button type="button" className="editor-button" onClick={() => {
      setError(false)
      setAttempt(value => value + 1)
    }}>重试</button>
  </p>
  if (!detail) return <p role="status">正在读取候选…</p>
  const {draft, version} = detail
  return (
    <section aria-label="计划候选详情" className="rounded-[8px] border border-subtle p-2">
      <h3 className="font-medium">{draft.draft.source.name} · v{draft.draft.row_version}</h3>
      <ul className="mt-1 space-y-1">
        {draft.draft.source.nodes.map(node => (
          <li key={node.node_id}>
            {version?.node_metadata[node.node_id]?.title ?? node.node_id} · {node.task_contract.objective}
          </li>
        ))}
      </ul>
    </section>
  )
}

export function PlanningUsageDetails({ usage, load, revision }: {
  usage?: PlanningUsageWire
  load?: () => Promise<{usage?: PlanningUsageWire}>
  revision?: number
}) {
  const [open, setOpen] = useState(false)
  const [received, setReceived] = useState<PlanningUsageWire | null>(null)
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const loadRef = useRef(load)
  loadRef.current = load
  const canLoad = load !== undefined
  useEffect(() => {
    if (!open || usage !== undefined || !canLoad) return
    let cancelled = false
    setFailed(false)
    void loadRef.current?.().then(value => {
      if (!cancelled) { setReceived(value.usage ?? null); setFailed(value.usage === undefined) }
    }, () => { if (!cancelled) setFailed(true) })
    return () => { cancelled = true }
  }, [canLoad, open, revision, retry, usage])
  const loaded = usage ?? received
  return <details className="text-xs text-secondary" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>生成用量</summary>
    {loaded === null ? (failed
      ? <p role="alert">生成用量读取失败。{' '}<button type="button" className="editor-button" onClick={() => setRetry(value => value + 1)}>重试</button></p>
      : <p role="status">正在读取生成用量…</p>)
      : <PlanningUsageFacts usage={loaded}/>}
  </details>
}

function PlanningUsageFacts({ usage }: { usage: PlanningUsageWire }) {
  const reported = usage.reported_cost
  return (
    <>
      <p className="font-mono">
        {usage.attempts} 次规划请求 ·{' '}
        {usage.availability === 'available' && usage.total_tokens !== null
          ? `${usage.total_tokens} tokens`
          : '用量不可用'}
      </p>
      {reported && reported.amounts.length > 0 ? (
        <div>
          <p>
            {reported.availability === 'complete' ? '服务商报告费用' : '已知费用下界'}
            {' · '}{reported.observed_requests}/{reported.expected_requests ?? '?'} 次请求有费用记录
          </p>
          <ul className="font-mono">
            {reported.amounts.map((amount) => (
              <li key={`${amount.currency}/${amount.source}`}>
                {amount.currency} {amount.amount_minor} 最小货币单位 · {amount.source}
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <p>费用不可用</p>
      )}
    </>
  )
}

/** Read-only frozen run topology with live node status overlaid; the graph
 *  never changes after start even when the draft is edited later. */
function FrozenRunTopology({
  active,
  runId,
  isLatestRun,
  runView,
  error,
  onRetry,
  draftAvailable,
  onShowDraft,
  selectedNodeId: controlledNodeId,
  onSelectNode,
}: {
  active: boolean
  runId: string
  isLatestRun: boolean
  runView: import('../api/types').RunViewWire | null
  error: string | null
  onRetry: () => void
  draftAvailable: boolean
  onShowDraft: () => void
  selectedNodeId?: string | null
  onSelectNode?: (nodeId: string | null) => void
}) {
  const [localSelectedNodeId, setLocalSelectedNodeId] = useState<string | null>(null)
  const graph = useMemo(
    () => (runView !== null ? parseRevision(runView.revision) : null),
    [runView],
  )
  const direct = graph !== null && isDirectRun(graph)
  const layout = useMemo(
    () => (active && graph !== null && !direct ? buildGraphLayout(graph, runView?.nodes ?? [], { inherited: runView?.inherited_artifacts }) : null),
    [active, graph, direct, runView],
  )
  const selectedNodeId = controlledNodeId !== undefined ? controlledNodeId : localSelectedNodeId
  const effectiveSelectedNodeId =
    selectedNodeId ?? (direct && graph !== null ? graph.nodes[0]?.node_id ?? null : null)
  const handleSelectNode = (nodeId: string | null) => {
    if (onSelectNode !== undefined) {
      onSelectNode(nodeId)
    } else {
      setLocalSelectedNodeId(nodeId)
    }
  }
  const selectedNode = useMemo(
    () =>
      effectiveSelectedNodeId === null
        ? null
        : runView?.nodes.find((item) => item.node.node_id === effectiveSelectedNodeId) ?? null,
    [runView, effectiveSelectedNodeId],
  )
  return (
    <section className="flex flex-col gap-2" aria-label="运行拓扑（冻结）" data-workflow-run-id={runId}>
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <span className="rounded-[8px] border border-subtle px-1.5 py-0.5 text-secondary">
          运行图 · 只读{!isLatestRun ? ` · ${shortId(runId)}` : ''}
        </span>
        {draftAvailable && (
          <button type="button" className="editor-button" onClick={onShowDraft}>查看当前草稿</button>
        )}

      </div>
      {error && <p role="alert" className="text-xs text-failed">{error}{' '}
        <button type="button" className="editor-button" onClick={onRetry}>重试</button>
      </p>}
      {active && (graph !== null && direct ? (
        <DirectNodeCard
          nodeView={selectedNode}
          revisionNode={graph.nodes[0] as (typeof graph.nodes)[number]}
          selected={effectiveSelectedNodeId === graph.nodes[0]?.node_id}
          onSelect={() => handleSelectNode(graph.nodes[0]?.node_id ?? null)}
        />
      ) : layout !== null ? (
        <RunGraph
          key={runId}
          layout={layout}
          selectedNodeId={effectiveSelectedNodeId}
          onSelectNode={handleSelectNode}
        />
      ) : !error ? (
        <p className="rounded-[10px] border border-subtle bg-raised p-3 text-xs text-secondary">运行详情加载中…</p>
      ) : null)}
      {effectiveSelectedNodeId !== null && (
        <p className="text-xs text-secondary">
          节点 {effectiveSelectedNodeId}
          {selectedNode !== null
            ? ` · 状态 ${nodeStatusText(
                WORKFLOW_STATUS_LABELS[selectedNode.node.status] ?? selectedNode.node.status,
                selectedNode.execution,
              )}`
            : runView !== null
              ? ' · 尚未创建运行记录'
              : ''}
          ；完整运行详情见下方运行记录。
        </p>
      )}
    </section>
  )
}

export function RunStatusCard({ view, phase }: { view: TaskPlanViewWire; phase: ReturnType<typeof taskPlanPhase> }) {
  const run = view.run
  if (run === null) return null
  return (
    <section className="rounded-[10px] border border-subtle bg-raised p-3 text-xs" aria-label="当前运行">
      <p>运行 {run.workflow_run_id.slice(-8)} · 状态 {WORKFLOW_STATUS_LABELS[run.status] ?? run.status}
        {run.result_status !== null && (run.result_status === 'succeeded' ? ' · 成功' : ' · 需要修订')}</p>
      {(phase === 'pausing' || run.status === 'draining') && (
        <p role="status" className="mt-1 text-blocked">正在暂停…</p>
      )}
      {view.candidate !== null && view.candidate.origin !== 'replan' && (
        <p className="mt-1 text-secondary">
          修改摘要：已执行锁定 {view.candidate.past_node_ids.length} 个
          {view.candidate.added_node_ids !== undefined && view.candidate.added_node_ids.length > 0 ? ` · 新增 ${view.candidate.added_node_ids.join(', ')}` : ''}
          {view.candidate.removed_node_ids !== undefined && view.candidate.removed_node_ids.length > 0 ? ` · 删除 ${view.candidate.removed_node_ids.join(', ')}` : ''}
          {view.candidate.stable ? ' · 已暂停' : view.candidate.handoff_wait === 'suspended_node' ? ' · 当前步骤挂起' : ' · 正在暂停'}
        </p>
      )}
      <p className="mt-1 text-secondary">当前节点：{run.active_node_ids.length > 0 ? run.active_node_ids.join(', ') : '无'}</p>
      {run.nodes.length > 0 && (
        <ul className="mt-1 space-y-0.5" aria-label="节点状态">
          {run.nodes.map((node) => (
            <li key={node.node_id}>
              {node.node_id} · {nodeStatusText(
                WORKFLOW_STATUS_LABELS[node.status] ?? node.status,
                node.execution,
              )}
              {node.inherited === true ? ' · 继承自上一运行' : ''}
            </li>
          ))}
        </ul>
      )}
      <details><summary>运行用量</summary><p className="mt-1 font-mono text-secondary">
        {run.agent_generation_request_count ?? 0} 次模型请求（累计 {run.lineage_agent_generation_request_count ?? 0}）
      </p></details>

    </section>
  )
}

export function PlanAdjustmentCard({ candidate }: { candidate: TaskPlanCandidateWire }) {
  const added = candidate.added_node_ids ?? []
  const removed = candidate.removed_node_ids ?? []
  const changed = candidate.changed_node_ids ?? []
  return (
    <article className="rounded-[10px] border border-accent p-3 text-xs" aria-label="计划调整">
      <h3 className="text-sm font-medium">计划调整</h3>
      <p className="mt-1 text-secondary">
        {candidate.reason ?? (candidate.origin === 'user' ? '按要求调整尚未开始的步骤' : '系统建议调整尚未开始的工作')}
      </p>
      <p className="mt-1">
        已执行锁定 {candidate.past_node_ids.length} 个
        {added.length > 0 ? ` · 新增 ${added.join(', ')}` : ''}
        {removed.length > 0 ? ` · 删除 ${removed.join(', ')}` : ''}
        {changed.length > 0 ? ` · 任务变更 ${changed.join(', ')}` : ''}
      </p>
      {candidate.added_edges?.length ? <p className="mt-1">新增依赖 {candidate.added_edges.map(([from, to]) => `${from} → ${to}`).join('、')}</p> : null}
      {candidate.removed_edges?.length ? <p className="mt-1">移除依赖 {candidate.removed_edges.map(([from, to]) => `${from} → ${to}`).join('、')}</p> : null}
      <p className="mt-1 text-secondary">
        {candidate.stable ? '待确认' : candidate.handoff_wait === 'suspended_node' ? '当前步骤还有挂起的执行段。完成该步骤后可应用修改。' : '暂停完成后可应用修改。'}
      </p>
    </article>
  )
}

function PlanStatusLine({ phase, view, operation }: {
  phase: ReturnType<typeof taskPlanPhase>
  view: TaskPlanViewWire | null
  operation: TaskPlanViewWire['operations'][number] | null
}) {
  const label = phase === 'paused' && view?.run?.nodes.some(node => node.execution?.reason === 'provider_failure')
    ? '模型请求中断，工作流待恢复' : taskPlanPhaseLabel(phase)
  return (
    <div className="rounded-[10px] border border-subtle bg-raised p-3">
      <p className="text-sm font-medium">{label}</p>
      {taskPlanStatusHint(phase, view, operation) && <p className="mt-1 text-xs text-secondary">{taskPlanStatusHint(phase, view, operation)}</p>}

    </div>
  )
}

const ISSUE_HINTS: Record<string, string> = {
  frozen_draft_missing: '执行时冻结的计划草稿已不可读；运行定义与 DAG 仍见下方运行详情。',
}

/**
 * Ownership banner for an isolated workflow-node session: which task and node
 * it executes, the owning run, and the plan version that run was admitted
 * with. Control actions stay in the root conversation and the run details
 * below; this card is informational by design.
 */
export function ExecutionOwnershipCard({ ownership, plan, onReturnToRoot }: {
  ownership: SessionOwnershipWire
  plan: TaskPlanFrozenPlanWire | null
  onReturnToRoot?: (() => void) | null
}) {
  return (
    <article className="rounded-[10px] border border-accent bg-raised p-3 text-xs" aria-label="执行归属">
      <p className="text-sm font-medium">
        工作流执行节点{ownership.node_id ? ` · ${ownership.node_id}` : ''}
        {ownership.node_attempt !== null && ownership.node_attempt > 1 ? `（第 ${ownership.node_attempt} 次尝试）` : ''}
      </p>
      <p className="mt-1">
        节点状态 {ownership.node_status ? WORKFLOW_STATUS_LABELS[ownership.node_status] ?? ownership.node_status : '未知'}
        {ownership.workflow_run_id !== null && ownership.workflow_status !== null && (
          <> · 所属运行 {shortId(ownership.workflow_run_id)} · {WORKFLOW_STATUS_LABELS[ownership.workflow_status] ?? ownership.workflow_status}</>
        )}
      </p>
      {plan?.mode === 'frozen' && (
        <p className="mt-1">
          执行依据：冻结计划 v{plan.draft_version ?? '—'}
          {plan.origin === 'repair' ? '（修复计划）' : ''}
        </p>
      )}
      {plan?.mode === 'frozen' && plan.source !== null && plan.source.nodes.length > 0 && (
        <ul className="mt-1 space-y-0.5" aria-label="冻结计划节点">
          {plan.source.nodes.map((node) => (
            <li key={node.node_id}>
              {node.node_id} · {node.task_contract.objective}
            </li>
          ))}
        </ul>
      )}
      {plan?.mode === 'direct' && (
        <p className="mt-1">已发布工作流</p>
      )}
      {ownership.issues.length > 0 && (
        <ul role="alert" className="mt-1 space-y-0.5 text-failed" aria-label="归属提示">
          {ownership.issues.map((issue) => (
            <li key={issue}>{ISSUE_HINTS[issue] ?? `归属信息不完整：${issue}`}</li>
          ))}
        </ul>
      )}

      {onReturnToRoot && ownership.root_session_id !== null && (
        <button type="button" className="editor-button mt-2" onClick={onReturnToRoot}>返回主对话</button>
      )}
    </article>
  )
}
