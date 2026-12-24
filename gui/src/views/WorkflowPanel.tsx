import { outcomeSummary } from './lib/outcomePresentation'
import { useCallback, useEffect, useMemo, useState, useSyncExternalStore } from 'react'
import type { ApiClient } from '../api/client'
import type { RunViewWire, WorkflowRunWire } from '../api/types'
import { EmptyState } from '../components/EmptyState'
import { StatusDot } from '../components/StatusDot'
import { useRunView } from '../state/runView'
import type { SyncStore, WorkflowRunProjection } from '../state/sync'
import { budgetDisplay, preRunSummaryLine, type BudgetDisplay } from './lib/budget'
import { buildGraphLayout, isDirectRun, parseRevision } from './lib/graph'
import { RUN_RELATION_LABELS, TASK_STATUS_LABELS, shortId } from './lib/labels'
import { DirectNodeCard } from './DirectNodeCard'
import { NodeDetail } from './NodeDetail'

import { RunControls } from './RunControls'
import { RunGraph } from './RunGraph'
import { WorkflowOutput } from './WorkflowOutput'

export function sortWorkflowRuns(
  runs: readonly WorkflowRunProjection[],
): WorkflowRunProjection[] {
  return [...runs].sort((a, b) =>
    (b.run.started_at ?? b.run.admission_deadline_at ?? '').localeCompare(
      a.run.started_at ?? a.run.admission_deadline_at ?? '',
    ),
  )
}

/**
 * Run-record entry: run selector (with lineage labels), run header, budget,
 * and the graph — Direct runs render as a linear card, multi-node runs as a
 * read-only React Flow canvas. While the task-plan panel already leads with
 * the same run's frozen topology (`hideGraph`), this section skips its own
 * canvas and keeps only the details, so the same graph never renders twice.
 */
export function WorkflowPanel({
  embedded = false,
  client,
  store,
  runs,
  composerRunIds,
  pendingReplanRunId,
  onEditPending,
  focusNodeId,
  focusNodeRunId = null,
  hideGraph = false,
  initialRunId = null,
  selectedRunId: controlledRunId,
  onSelectRun,
  selectedNodeId: controlledNodeId,
  onSelectNode,
  active = true,
}: {
  embedded?: boolean
  client: ApiClient
  store: SyncStore
  runs: WorkflowRunProjection[]
  composerRunIds?: ReadonlySet<string>
  pendingReplanRunId?: string
  /** Provided by a later slice; wiring the pause → edit-pending flow. */
  onEditPending?: (run: WorkflowRunWire, view: RunViewWire) => void
  /** Node the viewer arrived from (execution-node sessions); selected until the user picks another. */
  focusNodeId?: string | null
  /** Explicit node_run_id locator from InspectorTarget; resolved against the selected run view. */
  focusNodeRunId?: string | null
  hideGraph?: boolean
  /** Optional run identity supplied by an Inspector target (uncontrolled mode). */
  initialRunId?: string | null
  /** Controlled run selection shared with TaskPlanPanel inside PlanWorkflowInspector. */
  selectedRunId?: string | null
  onSelectRun?: (runId: string) => void
  /** Controlled per-run node selection shared with TaskPlanPanel's graph. */
  selectedNodeId?: string | null
  onSelectNode?: (nodeId: string | null) => void
  /** Inactive Inspector tabs stay mounted but must not start run-view reads. */
  active?: boolean
}) {
  const [chosenRunId, setChosenRunId] = useState<string | null>(initialRunId)
  const [uncontrolledNodeByRun, setUncontrolledNodeByRun] = useState<Record<string, string | null>>({})

  const orderedRuns = useMemo(() => sortWorkflowRuns(runs), [runs])
  const selectedProjection =
    controlledRunId !== undefined
      ? controlledRunId === null
        ? undefined
        : orderedRuns.find(item => item.run.workflow_run_id === controlledRunId)
      : chosenRunId === null
        ? orderedRuns[0]
        : orderedRuns.find(item => item.run.workflow_run_id === chosenRunId)
  const selectedRunId =
    controlledRunId !== undefined
      ? controlledRunId
      : (selectedProjection?.run.workflow_run_id ?? chosenRunId)

  useEffect(() => {
    setChosenRunId(initialRunId)
  }, [initialRunId])

  const { view: rawRunView, error: runViewError, retry: retryRunView } = useRunView(
    client,
    store,
    selectedRunId,
    active,
  )
  const runView =
    rawRunView !== null && rawRunView.run.workflow_run_id === selectedRunId ? rawRunView : null
  const selectedRun = selectedProjection ?? (runView ? { run: runView.run } : null)
  const rootTaskRunId = selectedRun?.run.root_task_run_id ?? null
  const subscribe = useCallback((listener: () => void) => active ? store.subscribe(listener) : () => {}, [active, store])
  const readRootTask = useCallback(
    () => rootTaskRunId === null ? null : store.getState().tasks.get(rootTaskRunId) ?? null,
    [rootTaskRunId, store],
  )
  const cachedTask = useSyncExternalStore(subscribe, readRootTask, readRootTask)
  const detailTask = runView?.root_task ?? null
  const rootTask = detailTask && (!cachedTask || detailTask.row_version > cachedTask.row_version)
    ? detailTask : cachedTask
  useEffect(() => {
    if (!active || rootTaskRunId === null || rootTask !== null) return
    let cancelled = false
    void client.getTask(rootTaskRunId).then(task => {
      if (!cancelled) store.rememberTask(task)
    }, () => {})
    return () => { cancelled = true }
  }, [active, client, store, rootTaskRunId, rootTask])

  // Graph mapping must stay above the empty-state return: hooks can never be
  // conditional, and a run appearing later would otherwise add hook slots.
  const graph = useMemo(() => (runView !== null ? parseRevision(runView.revision) : null), [runView])
  const direct = graph !== null && isDirectRun(graph)
  const layout = useMemo(
    () => (active && !hideGraph && graph !== null && !direct ? buildGraphLayout(graph, runView?.nodes ?? [], { inherited: runView?.inherited_artifacts }) : null),
    [active, hideGraph, graph, direct, runView],
  )

  if (selectedRun === null) {
    return (
      <section className={embedded ? 'flex flex-col' : 'flex h-full flex-col overflow-y-auto'} aria-label="运行记录">
        <h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">运行记录</h2>
        {runViewError ? <p role="alert" className="p-3 text-xs text-failed">{runViewError}{' '}
          <button type="button" className="editor-button" onClick={retryRunView}>重试</button>
        </p> : <EmptyState title={selectedRunId === null ? '该任务暂无运行记录' : '运行详情加载中…'} />}
      </section>
    )
  }

  const budget: BudgetDisplay = budgetDisplay(
    runView?.agent_generation_request_count ?? 0,
    selectedRun.run.budget_snapshot.max_agent_generation_requests,
    runView?.lineage_agent_generation_request_count ?? 0,
  )
  const activeSelectedNodeId =
    controlledNodeId !== undefined
      ? controlledNodeId
      : selectedRunId !== null
        ? (uncontrolledNodeByRun[selectedRunId] ?? null)
        : null
  const handleSelectNode = (nodeId: string | null) => {
    if (onSelectNode !== undefined) {
      onSelectNode(nodeId)
    } else if (selectedRunId !== null) {
      setUncontrolledNodeByRun((current) =>
        current[selectedRunId] === nodeId ? current : { ...current, [selectedRunId]: nodeId },
      )
    }
  }
  const targetNodeId =
    focusNodeRunId !== null && runView !== null
      ? runView.nodes.find((item) => item.node.node_run_id === focusNodeRunId)?.node.node_id ?? null
      : null
  const focusInGraph =
    focusNodeId != null && graph !== null && graph.nodes.some((node) => node.node_id === focusNodeId)
  const effectiveSelectedNodeId =
    activeSelectedNodeId ??
    targetNodeId ??
    (focusInGraph ? focusNodeId : null) ??
    (direct && graph !== null ? graph.nodes[0]?.node_id : null) ??
    null
  const selectedNodeView =
    runView?.nodes.find((item) => item.node.node_id === effectiveSelectedNodeId) ?? null
  const inheritedNode = runView?.inherited_artifacts.find(item => item.source_node_id === effectiveSelectedNodeId)
  const selectedRevisionNode =
    graph?.nodes.find((node) => node.node_id === effectiveSelectedNodeId) ?? null
  const outcome = runView?.terminal_outcome
  const outcomeStatus = rootTask?.status ?? outcome?.task_status
  const returned = outcomeStatus === 'open' && outcome?.task_status === 'ready_for_acceptance'
  const outcomeLabel = returned ? '已退回修正' : outcomeStatus === undefined ? null : TASK_STATUS_LABELS[outcomeStatus]

  return (
    <section className={embedded ? 'flex flex-col' : 'flex h-full flex-col overflow-y-auto'} aria-label="运行记录">
      <h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">运行记录</h2>

      {orderedRuns.length > 1 && (
        <ul aria-label="运行列表" className="flex flex-col gap-0.5 px-3 pb-2">
          {orderedRuns.map((item, index) => (
            <li key={item.run.workflow_run_id}>
              <button
                type="button"
                aria-current={
                  item.run.workflow_run_id === selectedRun.run.workflow_run_id ? 'true' : undefined
                }
                onClick={() => {
                  if (onSelectRun !== undefined) {
                    onSelectRun(item.run.workflow_run_id)
                  } else {
                    setChosenRunId(item.run.workflow_run_id)
                  }
                }}
                className={`flex w-full items-center gap-2 rounded-[8px] px-2 py-1.5 text-left text-xs transition-colors duration-150 hover:bg-base ${
                  item.run.workflow_run_id === selectedRun.run.workflow_run_id
                    ? 'bg-base text-accent'
                    : 'text-primary'
                }`}
              >
                <StatusDot status={item.run.status} />
                <span className="font-mono">第 {orderedRuns.length - index} 次运行</span>
                <span className="ml-auto text-secondary">
                  {RUN_RELATION_LABELS[item.run.run_relation]}

                </span>
              </button>
            </li>
          ))}
        </ul>
      )}

      <div className="flex flex-col gap-3 px-4 pb-4">
        <header className="rounded-[10px] border border-subtle bg-raised p-3">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="font-serif text-base font-medium text-primary">
              {graph?.name ?? '未命名工作流'}
            </span>
            <StatusDot status={selectedRun.run.status} className="text-xs" />
          </div>
          <details className="mt-2 text-xs text-secondary">
            <summary>运行详情</summary>
            <p>模型请求 {budget.current}{budget.lineage !== null && ` · ${budget.lineage}`}</p>
            {runView !== null && <p>{preRunSummaryLine(runView.pre_run_summary)}</p>}
            {selectedRun.run.result_status !== null &&
              <p>结果 · {selectedRun.run.result_status === 'succeeded' ? '成功' : '需要修订'}</p>}
            <details className="break-all"><summary>技术诊断信息</summary>
              <p>{selectedRun.run.workflow_run_id} · {selectedRun.run.workflow_revision_id}</p>
              {selectedRun.run.parent_run_id && <p>上一次运行 · {selectedRun.run.parent_run_id}</p>}
              {selectedRun.run.superseded_reason && <p>{selectedRun.run.superseded_reason}</p>}
            </details>
          </details>
          <RunControls
            key={selectedRun.run.workflow_run_id}
            run={selectedRun.run}
            runView={runView}
            client={client}
            rootTask={rootTask}
            hasPendingReplan={pendingReplanRunId === selectedRun.run.workflow_run_id ||
              (runView?.pending_replan_count ?? 0) > 0}
            hideLiveControls={composerRunIds?.has(selectedRun.run.workflow_run_id)}
            onEditPending={
              onEditPending !== undefined && runView !== null
                ? () =>
                    onEditPending(
                      runView.run.row_version >= selectedRun.run.row_version
                        ? runView.run
                        : selectedRun.run,
                      runView,
                    )
                : undefined
            }
          />
        </header>


        {runViewError && <p role="alert" className="text-xs text-failed">{runViewError}{' '}
          <button type="button" className="editor-button" onClick={retryRunView}>重试</button>
        </p>}
        {runView?.continuation_input_undelivered && (
          <p role="status" className="text-xs text-secondary">继续指令未投递，因为没有可接收的暂停步骤。</p>
        )}
        {outcome && outcomeStatus && <section aria-label="工作流任务结果" className="rounded-lg border border-subtle p-3 text-sm">
          {outcomeLabel && <p>{outcomeLabel}</p>}
          {!returned && outcomeSummary(outcome.summary, outcomeStatus) !== outcomeLabel && <p>{outcomeSummary(outcome.summary, outcomeStatus)}</p>}
          {outcome.unresolved_items.map((item,i)=><p key={i}>{item}</p>)}
        </section>}
        {runView?.effective_outputs.map(output=><WorkflowOutput key={[client.workspaceId, selectedRunId, output.node_id, output.output_slot, output.binding.artifact_id].join(':')} client={client} runId={selectedRunId!} artifactId={output.binding.artifact_id} label={`${output.node_id}.${output.output_slot}${output.inherited?'（继承）':''}`}/>)}

        {runView !== null && runView.inherited_artifacts.length > 0 && (
          <div className="rounded-[10px] border border-subtle bg-raised p-3 text-xs">
            <h3 className="font-medium tracking-wide text-secondary">
              继承的节点输出（{runView.inherited_artifacts.length}）
            </h3>
            <ul className="mt-1 flex flex-col gap-0.5 font-mono text-secondary">
              {runView.inherited_artifacts.map((item) => (
                <li key={`${item.source_node_run_id}:${item.output_slot}`}>
                  {item.source_node_id}.{item.output_slot} ← {shortId(item.source_workflow_run_id)}
                </li>
              ))}
            </ul>
          </div>
        )}

        {active && !hideGraph &&
          (graph === null ? (
            !runViewError && <EmptyState title="运行详情加载中…" />
          ) : direct ? (
            <DirectNodeCard
              nodeView={selectedNodeView}
              revisionNode={graph.nodes[0] as (typeof graph.nodes)[number]}
              selected={effectiveSelectedNodeId === graph.nodes[0]?.node_id}
              onSelect={() => handleSelectNode(graph.nodes[0]?.node_id ?? null)}
            />
          ) : (
            layout !== null && (
              <RunGraph
                key={`graph:${runView?.run.workflow_run_id ?? selectedRun.run.workflow_run_id}`}
                layout={layout}
                selectedNodeId={effectiveSelectedNodeId}
                onSelectNode={handleSelectNode}
              />
            )
          ))}

        {effectiveSelectedNodeId !== null &&
          (selectedNodeView !== null ? (
            <NodeDetail
              nodeView={selectedNodeView}
              revisionNode={selectedRevisionNode}
              client={client}
              active={active}
            />
          ) : runView !== null ? (
            <div className="rounded-[10px] border border-subtle bg-raised p-4 text-sm text-secondary">
              节点 <span className="font-mono text-xs">{effectiveSelectedNodeId}</span>{' '}
              {inheritedNode
                ? <>已继承运行 {shortId(inheritedNode.source_workflow_run_id)} 的输出，本次未重复执行。</>
                : '尚未创建运行记录。'}
            </div>
          ) : null)}
      </div>
    </section>
  )
}
