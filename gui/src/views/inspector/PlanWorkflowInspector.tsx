import { Suspense, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { PlanDraftPreview, TaskPlanPanel } from '../TaskPlanPanel'
import { WorkflowPanel, sortWorkflowRuns } from '../WorkflowPanel'
import { WORKFLOW_STATUS_LABELS } from '../lib/labels'
import { blockerText, taskPlanPhase, taskPlanPhaseLabel } from '../lib/taskPlan'
import { buttonClass } from '../management/styles'
import type { InspectorBodyProps } from './InspectorBodyProps'
import type { WorkflowRunProjection } from '../../state/sync'

function WorkflowUnavailable({ message }: { message: string }) {
  return <section className="flex h-full flex-col overflow-y-auto" aria-label="计划与工作流" data-inspector-kind="workflow">
    <h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">计划与工作流</h2>
    <p className="px-4 pb-4 text-sm text-secondary">{message}</p>
  </section>
}

/**
 * The one mounted workflow body. Root sessions let TaskPlanPanel lead with
 * the editable/frozen plan graph; node sessions let WorkflowPanel lead with
 * the owning run graph while the plan panel stays an ownership summary.
 */
export function PlanWorkflowInspector({ target, active, client, syncStore, planStore, connection, runs, composerRunIds, showRun = false, onPreferRun, onReturnToRoot, onWorkflowEdit, focusNodeId, onNavigate, inspectorStore, registerGuard }: InspectorBodyProps) {
  if (!client || !syncStore || !planStore || connection === undefined) {
    return <WorkflowUnavailable message="计划与工作流需要在 Chat 会话中打开。" />
  }
  return <PlanWorkflowContent
    target={target}
    active={active}
    client={client}
    syncStore={syncStore}
    planStore={planStore}
    connection={connection}
    runs={runs}
    composerRunIds={composerRunIds}
    showRun={showRun}
    onPreferRun={preferRun => {
      const current = inspectorStore?.getState()
      if (preferRun && current?.visible && current.activeTab === 'workflow' &&
        target?.workflowDraftId && current.targets.workflow?.workflowDraftId === target.workflowDraftId) {
        inspectorStore?.openInspectorTab('workflow', {})
      }
      onPreferRun?.(preferRun)
    }}
    onReturnToRoot={onReturnToRoot}
    onWorkflowEdit={onWorkflowEdit}
    focusNodeId={focusNodeId}
    onNavigate={onNavigate}
    registerGuard={registerGuard}
    onReturnToCurrentPlan={() => {
      inspectorStore?.openInspectorTab('workflow', {})
      onPreferRun?.(false)
    }}
  />
}

function PlanWorkflowContent({ target, active, client, syncStore, planStore, connection, runs, composerRunIds, showRun, onPreferRun, onReturnToRoot, onWorkflowEdit, focusNodeId, onNavigate, registerGuard, onReturnToCurrentPlan }: InspectorBodyProps & {
  onReturnToCurrentPlan: () => void
  client: NonNullable<InspectorBodyProps['client']>
  syncStore: NonNullable<InspectorBodyProps['syncStore']>
  planStore: NonNullable<InspectorBodyProps['planStore']>
  connection: string
}) {
  const planState = useSyncExternalStore(planStore.subscribe, planStore.getState)
  const ownership = planState.view?.ownership
  const draftId = target?.workflowDraftId
  const loadHistory = active && ownership?.role !== 'node' &&
    (!draftId || draftId === planState.view?.draft?.draft.draft_id)
  const [after, setAfter] = useState<string>()
  const [next, setNext] = useState<string | null>(null)
  const [historyError, setHistoryError] = useState(false)
  const [historyRetry, setHistoryRetry] = useState(0)
  const targetRunId = target?.workflowRunId ?? (ownership?.role === 'node' ? ownership.workflow_run_id : null)
  const [chosenRunId, setChosenRunId] = useState<string | null>(targetRunId)
  const [selectedNodeByRun, setSelectedNodeByRun] = useState<Record<string, string | null>>({})
  const sectionRef = useRef<HTMLElement>(null)

  useEffect(() => {
    setChosenRunId(targetRunId)
  }, [targetRunId])

  useEffect(() => {
    if (!target?.nodeRunId || !targetRunId) return
    setSelectedNodeByRun(current => {
      if (!(targetRunId in current)) return current
      const nextMap = { ...current }
      delete nextMap[targetRunId]
      return nextMap
    })
  }, [target?.nodeRunId, targetRunId])

  useEffect(() => {
    if (!loadHistory || connection !== 'live') return
    let disposed = false
    setNext(null)
    setHistoryError(false)
    void client.listWorkflowRuns(planStore.session, after).then(page => {
      if (disposed) return
      syncStore.rememberRunSummaries(page.workflow_runs)
      setNext(page.next_cursor)
    }, () => { if (!disposed) setHistoryError(true) })
    return () => { disposed = true }
  }, [after, client, connection, historyRetry, loadHistory, planStore.session, syncStore])

  const effectiveRuns = useMemo<WorkflowRunProjection[]>(() => {
    const base = [...(runs ?? [])]
    const known = new Set(base.map(item => item.run.workflow_run_id))
    const storeRuns = syncStore.getState().workflowRuns
    for (const candidateId of [targetRunId, chosenRunId]) {
      if (candidateId === null || known.has(candidateId)) continue
      const candidate = storeRuns.get(candidateId)
      if (candidate !== undefined) {
        base.push(candidate)
        known.add(candidateId)
      }
    }
    return base
  }, [chosenRunId, runs, syncStore, targetRunId])

  const latestRunId = useMemo(
    () => sortWorkflowRuns(effectiveRuns)[0]?.run.workflow_run_id, [effectiveRuns],
  )
  const selectedRunId = chosenRunId ?? latestRunId ?? planState.view?.run?.workflow_run_id ?? null
  const selectedNodeId = selectedRunId !== null ? (selectedNodeByRun[selectedRunId] ?? null) : null
  const handleSelectNode = useCallback(
    (nodeId: string | null) => {
      if (selectedRunId === null) return
      setSelectedNodeByRun(current =>
        current[selectedRunId] === nodeId ? current : { ...current, [selectedRunId]: nodeId },
      )
    },
    [selectedRunId],
  )

  if (draftId && draftId !== planState.view?.draft?.draft.draft_id) {
    return active && <section className="flex h-full flex-col gap-2 overflow-y-auto p-3" aria-label="历史计划">
      <button type="button" className="editor-button self-start" onClick={onReturnToCurrentPlan}>返回当前计划</button>
      <PlanDraftPreview key={draftId} client={client} store={planStore} draftId={draftId}/>
    </section>
  }
  const hasPlan = planState.view?.draft != null
  const hasPlanActivity = hasPlan || planState.view?.binding != null ||
    (planState.view?.draft_options?.length ?? 0) > 0 ||
    (planState.view?.operations.length ?? 0) > 0 ||
    planState.view?.candidate != null
  const hasRuns = effectiveRuns.length > 0 || selectedRunId !== null
  const hasAnyError = planState.loadError !== null || planState.error !== null || historyError
  const isEmptyOrdinaryTask = !hasPlanActivity && !hasRuns && !hasAnyError && ownership?.role !== 'node'

  if (isEmptyOrdinaryTask) {
    return (
      <section className="flex h-full flex-col overflow-y-auto px-4 py-4 text-sm" aria-label="计划与工作流" data-inspector-kind="workflow">
        <h2 className="text-xs font-medium tracking-wide text-secondary">计划与工作流</h2>
        <div className="mt-3 rounded-[10px] border border-subtle bg-raised p-4">
          <p className="font-medium">这次任务没有计划</p>
          <p className="mt-1 text-xs text-secondary">
            普通对话默认直接执行，无需生成步骤。如需拆解多步骤任务，可在对话输入 /plan &lt;目标&gt;。
          </p>
          {onNavigate && (
            <div className="mt-3">
              <button
                type="button"
                className={buttonClass}
                onClick={() => onNavigate({ kind: 'editor', target: 'workflows' })}
              >
                前往创建计划
              </button>
            </div>
          )}
        </div>
        {!active && <span className="sr-only">计划与工作流已保留在后台</span>}
      </section>
    )
  }

  const showTaskPlanPanel = hasPlanActivity || planState.loadError !== null || planState.error !== null || ownership?.role === 'node'
  const displayRun = !draftId && selectedRunId !== null &&
    (showRun || !hasPlan || targetRunId !== null || ownership?.role === 'node')
  const taskPlanShowsGraph = showTaskPlanPanel && ownership?.role !== 'node' && displayRun && selectedRunId !== null
  const effectiveFocusNodeId =
    ownership?.role === 'node'
      ? ownership.workflow_run_id === selectedRunId
        ? (focusNodeId ?? ownership.node_id ?? null)
        : null
      : (focusNodeId ?? null)
  const effectiveFocusNodeRunId =
    target?.nodeRunId && (targetRunId === null || targetRunId === selectedRunId)
      ? target.nodeRunId
      : null

  const selectedProjection = effectiveRuns.find(item => item.run.workflow_run_id === selectedRunId) ?? null
  const planRun = planState.view?.run && (selectedRunId === null || planState.view.run.workflow_run_id === selectedRunId)
    ? planState.view.run
    : null
  const summaryRun = selectedProjection?.run ?? planRun
  const viewNodes = selectedProjection?.view?.nodes ?? []
  const planNodes = planRun?.nodes ?? []
  const completedCount = viewNodes.length > 0
    ? viewNodes.filter(item => item.node.status === 'completed').length
    : planNodes.filter(item => item.status === 'completed').length
  const totalSteps = viewNodes.length > 0
    ? viewNodes.length
    : planNodes.length > 0
      ? planNodes.length
      : (planState.view?.draft?.draft.source.nodes.length ?? 0)
  const phase = taskPlanPhase(planState.view)
  const progressText = summaryRun
    ? `${WORKFLOW_STATUS_LABELS[summaryRun.status] ?? summaryRun.status}${totalSteps > 0 ? ` · ${completedCount}/${totalSteps} 步完成` : ''}`
    : hasPlan
      ? `${taskPlanPhaseLabel(phase)}${totalSteps > 0 ? ` · 共 ${totalSteps} 步` : ''}`
      : null
  const currentStepNodeId = planRun?.active_node_ids?.[0]
    ?? viewNodes.find(item => ['running', 'paused', 'draining', 'blocked'].includes(item.node.status))?.node.node_id
    ?? planNodes.find(item => ['running', 'paused', 'draining', 'blocked'].includes(item.status))?.node_id
    ?? (hasPlan ? planState.view?.draft?.draft.source.nodes[0]?.node_id : undefined)
    ?? null
  const blockers: string[] = []
  const admissionBlocks = planState.view?.execution.blockers.filter(
    code => !summaryRun || code !== 'plan_already_started',
  )
  if (admissionBlocks?.length) blockers.push(blockerText(admissionBlocks))
  const problemNodes = viewNodes.length > 0
    ? viewNodes.filter(item => item.node.status === 'blocked' || item.node.status === 'failed').map(item => item.node.node_id)
    : planNodes.filter(item => item.status === 'blocked' || item.status === 'failed').map(item => item.node_id)
  if (problemNodes.length > 0) blockers.push(`受阻/失败节点：${problemNodes.join('、')}`)
  const pendingItems: string[] = []
  if (planState.view?.candidate) pendingItems.push('计划调整待确认')
  if (summaryRun?.status === 'paused') pendingItems.push('运行已暂停，等待继续或修改')
  if ((selectedProjection?.view?.pending_replan_count ?? 0) > 0) {
    pendingItems.push(`${selectedProjection!.view!.pending_replan_count} 项重规划待确认`)
  }
  if (hasPlan && !summaryRun && planState.view?.execution.allowed) {
    pendingItems.push('计划草稿就绪，等待确认开始')
  }

  const jumpToCurrentStep = () => {
    if (currentStepNodeId === null) return
    if (selectedRunId !== null) handleSelectNode(currentStepNodeId)
    const root = sectionRef.current
    if (!root) return
    const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
      ? CSS.escape(currentStepNodeId)
      : currentStepNodeId.replaceAll('"', '\\"')
    const targetEl = root.querySelector<HTMLElement>(
      `[data-node-id="${escaped}"], [aria-label="当前节点"], [aria-label="运行记录"]`,
    )
    if (targetEl && typeof targetEl.scrollIntoView === 'function') {
      targetEl.scrollIntoView({ block: 'nearest' })
    }
  }

  return <section ref={sectionRef} className="flex h-full flex-col overflow-y-auto" aria-label="计划与工作流" data-inspector-kind="workflow">
    {(hasRuns || hasPlan) && (
      <div className="mx-4 mt-3 rounded-[10px] border border-subtle bg-raised p-3 text-xs" aria-label="执行概览">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-medium text-primary">
            进度：{progressText ?? '已记录'}
          </span>
          {currentStepNodeId && (
            <button type="button" className={buttonClass} onClick={jumpToCurrentStep}>
              定位当前步骤（{currentStepNodeId}）
            </button>
          )}
        </div>
        {blockers.length > 0 && <p className="mt-1.5 text-failed">阻塞：{blockers.join('；')}</p>}
        {pendingItems.length > 0 && <p className="mt-1 text-blocked">待确认：{pendingItems.join('；')}</p>}
      </div>
    )}
    {hasPlan && selectedRunId !== null && ownership?.role !== 'node' && displayRun &&
      <button type="button" className="editor-button m-2 self-start" onClick={onReturnToCurrentPlan}>查看当前计划</button>}
    {showTaskPlanPanel && (
      <TaskPlanPanel
        store={planStore}
        client={client}
        syncStore={syncStore}
        connection={connection}
        showRun={displayRun ?? false}
        onPreferRun={preferRun => preferRun ? onPreferRun?.(true) : onReturnToCurrentPlan()}
        onReturnToRoot={onReturnToRoot}
        active={active}
        selectedRunId={selectedRunId}
        selectedNodeId={selectedNodeId}
        onSelectNode={handleSelectNode}
        registerGuard={registerGuard}
        hasRunReview={displayRun && onWorkflowEdit !== undefined}
        embedded
      />
    )}
    {(displayRun || (!hasPlan && effectiveRuns.length > 0) || historyError || next !== null) && <div className="border-t border-subtle">
      {loadHistory && next && <button type="button" className="editor-button m-3"
        onClick={() => setAfter(next)}>加载更多运行</button>}
      {loadHistory && historyError && <p role="alert" className="px-3 text-xs text-failed">运行列表读取失败。{' '}
        <button type="button" className="editor-button" onClick={() => setHistoryRetry(value => value + 1)}>重试</button>
      </p>}
      <Suspense fallback={<p className="p-3 text-sm text-secondary">正在加载运行图…</p>}>
        <WorkflowPanel
          client={client}
          store={syncStore}
          runs={effectiveRuns}
          composerRunIds={composerRunIds}
          pendingReplanRunId={planState.view?.candidate?.origin === 'replan'
            ? planState.view.candidate.parent_run_id : undefined}
          onEditPending={onWorkflowEdit}
          focusNodeId={effectiveFocusNodeId}
          focusNodeRunId={effectiveFocusNodeRunId}
          hideGraph={taskPlanShowsGraph}
          initialRunId={targetRunId}
          selectedRunId={selectedRunId}
          onSelectRun={setChosenRunId}
          selectedNodeId={selectedNodeId}
          onSelectNode={handleSelectNode}
          active={active}
          embedded
        />
      </Suspense>
    </div>}
    {!active && <span className="sr-only">计划与工作流已保留在后台</span>}
  </section>
}
