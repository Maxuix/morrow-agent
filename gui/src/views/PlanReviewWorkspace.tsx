import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import {
  isCredentialConfigured,
  type AgentDefinitionViewWire,
  type ArtifactContractCatalogWire,
  type FutureGraphPatchWire,
  type ModelRefWire,
  type PatchApplyResultWire,
  type PatchValidationWire,
  type RunViewWire,
  type WorkflowDefinitionSourceWire,
  type WorkflowDraftDiagnosticWire,
  type WorkflowRunWire,
  type WorkflowStatus,
} from '../api/types'
import { WorkflowEditor } from './WorkflowEditor'
import { RunPlanRevisions } from './workflow/RunPlanRevisions'
import { WorkflowDiagnostics } from './editor/WorkflowDiagnostics'
import { buildStepDisplayModels } from './editor/display'
import {
  buildPatchDraft,
  canApplyPatch,
  commandId,
  commandWasRejected,
  diffSummaryLines,
  nodeIsLocked,
  patchApplyErrorMessage,
  patchId,
  patchResultMessage,
  sourceFromRevision,
  structuralDiff,
} from './lib/editor'
import { RISK_REASON_LABELS } from './lib/labels'
import { safeErrorMessage } from './editor/diagnostics'

import type { DirtyGuard } from '../state/navigation'
import type { TaskPlanStore } from '../state/taskPlan'
import { LeaveGuardDialog, useLeavePrompt } from './management/LeaveGuard'
import { runHasChangeDraft } from './lib/taskPlan'
import { DraftPlanReview } from './DraftPlanReview'

import { RunPlanReadError, classifyRunPlanError, type RunPlanErrorInfo } from './RunPlanReadError'

export { RunPlanReadError, classifyRunPlanError, type RunPlanErrorInfo }

const STEP_STATUS_LABELS: Readonly<Record<WorkflowStatus, string>> = {
  queued: '待执行',
  running: '执行中',
  completed: '已完成',
  failed: '已失败',
  cancelled: '已取消',
  blocked: '已阻塞',
  draining: '收尾中',
  paused: '已暂停',
  superseded: '已接管',
}

interface GroupedRunStep {
  nodeId: string
  title: string
  agentName: string
  status: WorkflowStatus
  locked: boolean
  suspended: boolean
}

function groupRunPlanSteps(
  source: WorkflowDefinitionSourceWire,
  view: RunViewWire,
  agents: AgentDefinitionViewWire[],
): {
  completed: GroupedRunStep[]
  next: GroupedRunStep[]
  adjustable: GroupedRunStep[]
} {
  const displayById = new Map(buildStepDisplayModels(source, agents).map(model => [model.nodeId, model]))
  const nodeViewById = new Map(view.nodes.map(item => [item.node.node_id, item]))
  const steps: GroupedRunStep[] = source.nodes.map(node => {
    const nodeView = nodeViewById.get(node.node_id)
    const inherited = view.inherited_artifacts?.some(item => item.source_node_id === node.node_id)
    const status = nodeView?.node.status ?? (inherited ? 'completed' : 'queued')
    const display = displayById.get(node.node_id)
    return {
      nodeId: node.node_id,
      title: display?.cardTitle ?? node.node_id,
      agentName: display?.agentName ?? node.agent_definition_ref.definition_id,
      status,
      locked: nodeIsLocked(status),
      suspended: nodeView?.execution?.state === 'paused',
    }
  })

  const completed = steps.filter(step => step.locked)
  const futureIds = new Set(steps.filter(step => !step.locked).map(step => step.nodeId))
  const next: GroupedRunStep[] = []
  const adjustable: GroupedRunStep[] = []
  for (const step of steps) {
    if (step.locked) continue
    const hasFutureParent = source.edges.some(
      edge => edge.to_node_id === step.nodeId && futureIds.has(edge.from_node_id),
    )
    if (!hasFutureParent) next.push(step)
    else adjustable.push(step)
  }
  return { completed, next, adjustable }
}

interface RunReviewProps {
  client: ApiClient
  run: WorkflowRunWire
  view: RunViewWire
  workspaceId: string
  planStore?: TaskPlanStore | null
  connection?: string
  registerGuard?: (guard: DirtyGuard) => () => void
  onClose: () => void | boolean | Promise<boolean | void>
}

const subscribeEmpty = () => () => {}
const readEmptyPlan = () => null

export function PlanReviewWorkspace(props: RunReviewProps) {
  const { planStore, run, onClose, registerGuard, connection = 'live' } = props
  const state = useSyncExternalStore(planStore?.subscribe ?? subscribeEmpty, planStore?.getState ?? readEmptyPlan)
  const plan = state?.view ?? null
  const runId = run.workflow_run_id
  const hasDraft = runHasChangeDraft(plan, runId)
  const [preferDraft, setPreferDraft] = useState<boolean | null>(null)
  const showOriginal = useCallback(() => setPreferDraft(false), [])
  const currentRun = plan?.run?.workflow_run_id === runId ? plan.run : null
  const runStatus = currentRun && (currentRun.row_version ?? run.row_version) >= run.row_version
    ? currentRun.status : run.status
  const showDraft = preferDraft ?? (hasDraft && runStatus === 'paused')
  const canPrepare = currentRun !== null && plan?.allowed_actions.includes('change') &&
    runStatus === 'paused' && connection === 'live'

  if (showDraft && planStore && state) return (
    <main className="run-plan-review flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto p-4">
      <header className="mb-3 flex items-center gap-3">
        <button type="button" className="editor-button" onClick={() => void onClose()}>返回</button>
        <h1 className="text-sm font-medium">运行计划审阅</h1>
      </header>
      {hasDraft && plan?.draft ? <DraftPlanReview
        key={plan.draft.draft.draft_id}
        store={planStore}
        state={state}
        phase={state.phase}
        connection={connection}
        fullscreen={false}
        registerGuard={registerGuard}
        onStarted={() => void onClose()}
        onShowRun={showOriginal}
      /> : <p role="status" className="text-xs text-secondary">
        {hasDraft ? '返回对话即可描述修改。草稿就绪后可在这里审阅。' : '这份运行计划已处理。'}
      </p>}
      {(!hasDraft || !plan?.draft) && <button type="button" className="editor-button mt-3 self-start"
        onClick={showOriginal}>查看原计划</button>}
      {state.phase === 'generating' && <button type="button" className="editor-button mt-3 self-start"
        disabled={connection !== 'live' || planStore.generationControlsBlocked}
        onClick={() => void planStore.cancelGeneration()}>取消生成</button>}
      {state.error && <p className="text-xs text-failed" role="alert">{state.error}</p>}
      {state.notice && <p className="text-xs text-secondary" role="status">{state.notice}</p>}
    </main>
  )

  return <ManualRunReview {...props}
    hasChangeDraft={hasDraft}
    onManualEdit={showOriginal}
    changePending={Boolean(canPrepare && state?.busy)}
    changeError={canPrepare ? state?.error : null}
    onOpenChange={planStore && (hasDraft || canPrepare) ? async () => {
      if (!hasDraft) await planStore.prepareChange(currentRun)
      if (runHasChangeDraft(planStore.getState().view, runId)) setPreferDraft(true)
    } : undefined}
  />
}

function ManualRunReview({
  client,
  run,
  view,
  workspaceId,
  registerGuard,
  onClose,
  onOpenChange,
  onManualEdit,
  changePending = false,
  changeError,
  hasChangeDraft = false,
}: RunReviewProps & {
  onOpenChange?: () => Promise<void>
  onManualEdit: () => void
  changePending?: boolean
  changeError?: string | null
  hasChangeDraft?: boolean
}) {
  const [reloadedBaseline, setReloadedBaseline] = useState<{
    run: WorkflowRunWire
    view: RunViewWire
  } | null>(null)
  const effectiveRun =
    reloadedBaseline !== null &&
    reloadedBaseline.run.workflow_run_id === run.workflow_run_id &&
    reloadedBaseline.run.row_version >= run.row_version
      ? reloadedBaseline.run
      : run
  const effectiveView =
    reloadedBaseline !== null &&
    reloadedBaseline.run.workflow_run_id === run.workflow_run_id &&
    reloadedBaseline.run.row_version >= run.row_version
      ? reloadedBaseline.view
      : view
  const revisionSource = useMemo(
    () => sourceFromRevision(effectiveView.revision),
    [effectiveView.revision],
  )
  const [localSource, setLocalSource] = useState<WorkflowDefinitionSourceWire | null>(
    revisionSource,
  )
  const [proposalApplied, setProposalApplied] = useState(false)
  const [showRevisions, setShowRevisions] = useState(false)
  const canEdit = !hasChangeDraft && !changePending && !proposalApplied && effectiveRun.status === 'paused' && !effectiveRun.pending_terminal_intent
  const hasSuspendedStep = effectiveView.nodes.some(item => item.execution?.state === 'paused')
  const [modelOverrides, setModelOverrides] = useState<Record<string, ModelRefWire>>({})
  const [modelChoices, setModelChoices] = useState<{ model: ModelRefWire; configured: boolean }[]>([])
  const [agents, setAgents] = useState<AgentDefinitionViewWire[]>([])
  const [contracts, setContracts] = useState<ArtifactContractCatalogWire[]>([])
  const [catalogsLoading, setCatalogsLoading] = useState(true)
  const [catalogsError, setCatalogsError] = useState<string | null>(null)

  // Bind each preview response to the exact patch snapshot (patch identity,
  // parent row_version, and source) so an older preview can never arm apply
  // after either edits or a parent version move.
  const [previewState, setPreviewState] = useState<{
    patch: FutureGraphPatchWire
    result: PatchValidationWire
  } | null>(null)
  const [previewing, setPreviewing] = useState(false)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [applying, setApplying] = useState(false)
  const applyIntent = useRef<{ key: string; commandId: string } | null>(null)
  const [applyError, setApplyError] = useState<string | null>(null)
  const [applyDiagnostics, setApplyDiagnostics] = useState<WorkflowDraftDiagnosticWire[]>([])
  const [applied, setApplied] = useState<PatchApplyResultWire | null>(null)
  const [riskAcknowledged, setRiskAcknowledged] = useState(false)
  const [versionConflict, setVersionConflict] = useState(false)
  const [reloadingBaseline, setReloadingBaseline] = useState(false)
  const [baselineError, setBaselineError] = useState<unknown>(null)
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(revisionSource?.nodes[0]?.node_id ?? null)
  const [focusIssueSignal, setFocusIssueSignal] = useState(0)

  // One patch id per editor session — preview and apply must share it so the
  // server can treat them as the same logical patch.
  const workflowPatchIdRef = useRef<string | null>(null)
  if (workflowPatchIdRef.current === null) workflowPatchIdRef.current = patchId()
  const workflowPatchId = workflowPatchIdRef.current

  // Past/Future boundary: any node that was admitted/started (anything but
  // queued) is immutable history; WorkflowEditor renders those locked.
  const nodeStatuses = useMemo(() => {
    const map: Record<string, WorkflowStatus> = {}
    for (const item of effectiveView.inherited_artifacts ?? []) map[item.source_node_id] = 'completed'
    for (const item of effectiveView.nodes) map[item.node.node_id] = item.node.status
    return map
  }, [effectiveView.nodes, effectiveView.inherited_artifacts])

  const dirty = useMemo(
    () =>
      applied === null &&
      revisionSource !== null &&
      localSource !== null &&
      (structuralDiff(revisionSource, localSource).length > 0 || Object.keys(modelOverrides).length > 0),
    [applied, localSource, revisionSource, modelOverrides],
  )
  const { open: guardOpen, confirmLeave: promptLeave, settle: settleLeave } = useLeavePrompt()
  const dirtyRef = useRef(dirty)
  dirtyRef.current = dirty
  const confirmRef = useRef(promptLeave)
  confirmRef.current = promptLeave
  const skipGuardRef = useRef(false)
  useEffect(() => {
    if (dirty) onManualEdit()
  }, [dirty, onManualEdit])
  useEffect(() => {
    if (!registerGuard) return
    return registerGuard({
      isDirty: () => dirtyRef.current && !skipGuardRef.current,
      confirmLeave: () =>
        dirtyRef.current && !skipGuardRef.current
          ? confirmRef.current()
          : Promise.resolve(true),
    })
  }, [registerGuard])

  useEffect(() => {
    let cancelled = false
    setCatalogsLoading(true)
    setCatalogsError(null)
    if (typeof client.providerSettings === 'function') {
      void client.providerSettings().then(value => {
        if (!cancelled) setModelChoices(value.providers.flatMap(provider =>
          provider.models.map(model => ({
            model: {provider_id: provider.provider_id, model_id: model.model_id},
            configured: isCredentialConfigured(provider.credential_status),
          }))))
      }, () => {})
    }
    Promise.all([client.listAgentDefinitions(), client.editorCatalogs()])
      .then(([nextAgents, catalogs]) => {
        if (cancelled) return
        setAgents(nextAgents)
        setContracts(catalogs.contracts)
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setCatalogsError(safeErrorMessage(error, '助手目录加载失败'))
        }
      })
      .finally(() => {
        if (!cancelled) setCatalogsLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [client])

  const patch = useMemo<FutureGraphPatchWire | null>(
    () =>
      localSource === null
        ? null
        : {
            ...buildPatchDraft({
              workflow_patch_id: workflowPatchId,
              workspace_id: workspaceId,
              run: effectiveRun,
              source: localSource,
            }),
            node_models: Object.fromEntries(
              Object.entries(modelOverrides).filter(([id]) => localSource.nodes.some(node => node.node_id === id)),
            ),
          },
    [effectiveRun, localSource, modelOverrides, workflowPatchId, workspaceId],
  )
  const futureNodes = localSource?.nodes.filter(node => !nodeStatuses[node.node_id] || nodeStatuses[node.node_id] === 'queued') ?? []
  const preview =
    previewState !== null && previewState.patch === patch ? previewState.result : null

  // Latest patch snapshot: a validate response that resolves after the user
  // edited the graph must not re-arm apply against a different source.
  const patchRef = useRef<FutureGraphPatchWire | null>(null)
  patchRef.current = patch

  function handleSourceChange(source: WorkflowDefinitionSourceWire) {
    setLocalSource(source)
    applyIntent.current = null
    // A preview belongs to one source snapshot; editing invalidates it so the
    // apply button can never run against a stale validation.
    setPreviewState(null)
    setRiskAcknowledged(false)
    setPreviewError(null)
    setApplyError(null)
    setApplyDiagnostics([])
  }

  async function handlePreview() {
    if (patch === null || !canEdit) return
    const snapshot = patch
    setPreviewing(true)
    setPreviewError(null)
    setApplyError(null)
    setApplyDiagnostics([])
    try {
      const result = await client.validatePatch(snapshot)
      // Discard a result for a graph the user has since edited; they must
      // preview again before apply is armed.
      if (patchRef.current === snapshot) {
        setPreviewState({ patch: snapshot, result })
        setVersionConflict(false)
      }
    } catch (error) {
      if (patchRef.current === snapshot) {
        setPreviewState(null)
        setRiskAcknowledged(false)
        if (error instanceof ApiError && error.status === 409) {
          setVersionConflict(true)
        }
        setPreviewError(safeErrorMessage(patchApplyErrorMessage(error), '补丁预览失败'))
      }
    } finally {
      setPreviewing(false)
    }
  }

  async function handleApply() {
    if (!canEdit || hasSuspendedStep || applying || patch === null || preview === null || !canApplyPatch(preview, riskAcknowledged)) return
    const key = JSON.stringify(patch)
    const command = applyIntent.current?.key === key ? applyIntent.current.commandId : commandId('patch_apply')
    applyIntent.current = { key, commandId: command }
    setApplying(true)
    setApplyError(null)
    setApplyDiagnostics([])
    try {
      setApplied(await client.applyPatch(patch, command))
      applyIntent.current = null
      setVersionConflict(false)
    } catch (error) {
      if (commandWasRejected(error)) applyIntent.current = null
      if (error instanceof ApiError && error.status === 409) {
        setPreviewState(null)
        setRiskAcknowledged(false)
        setVersionConflict(true)
      }
      setApplyError(safeErrorMessage(patchApplyErrorMessage(error), '应用补丁失败'))
      if (error instanceof ApiError) setApplyDiagnostics(error.diagnostics)
    } finally {
      setApplying(false)
    }
  }

  async function handleReloadBaseline({ expectNonPaused = false } = {}) {
    if (typeof client.getRunView !== 'function') return
    setReloadingBaseline(true)
    setBaselineError(null)
    setPreviewError(null)
    setApplyError(null)
    setApplyDiagnostics([])
    try {
      const latestView = await client.getRunView(effectiveRun.workflow_run_id)
      setReloadedBaseline({ run: latestView.run, view: latestView })
      setPreviewState(null)
      setRiskAcknowledged(false)
      setVersionConflict(false)
      setModelOverrides({})
      if (!expectNonPaused && latestView.run.status !== 'paused') {
        setPreviewError('运行状态已变化，请查看最新状态。')
      }
    } catch (error) {
      setBaselineError(error)
      setPreviewError(safeErrorMessage(error, '重新读取基线失败'))
    } finally {
      setReloadingBaseline(false)
    }
  }

  async function handleRequestClose() {
    if (dirtyRef.current) {
      const confirmed = await promptLeave()
      if (!confirmed) return
      skipGuardRef.current = true
      const left = await onClose()
      if (left === false) skipGuardRef.current = false
      return
    }
    await onClose()
  }

  async function openChange() {
    if (dirtyRef.current && !await promptLeave()) return
    await onOpenChange?.()
  }

  const activeSource = localSource ?? revisionSource
  const groupedSteps = useMemo(
    () => activeSource ? groupRunPlanSteps(activeSource, effectiveView, agents) : null,
    [activeSource, agents, effectiveView],
  )

  return (
    <main className="run-plan-review flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex flex-wrap items-center gap-3 border-b border-subtle px-4 py-2">
        <button type="button" className="editor-button" onClick={() => void handleRequestClose()}>
          返回
        </button>
        <h1 className="text-sm font-medium">运行计划审阅</h1>
        {onOpenChange && (hasChangeDraft || effectiveRun.status === 'paused') &&
          <button type="button" className="editor-button" disabled={changePending || applying}
          onClick={() => void openChange()}>
          {hasChangeDraft ? '打开已起草的修改' : '在对话中起草修改'}
        </button>}
        {changeError && <p role="alert" className="text-xs text-failed">{changeError}</p>}
        <span className="rounded-[8px] border border-paused px-2 py-0.5 text-xs text-paused">
          {canEdit ? "已暂停，可编辑后续步骤" : "查看运行计划"}
        </span>
        <details className="break-all text-xs text-secondary"><summary>技术诊断信息</summary>
          <p>{effectiveRun.workflow_run_id}</p>
          {applied && <p>{applied.workflow_revision_id} · {applied.child_run?.workflow_run_id}</p>}
        </details>
        <span className="text-xs text-secondary">
          {proposalApplied ? '计划调整已应用，后续步骤将按新计划执行。' : hasSuspendedStep ? "可以编辑计划，继续并完成挂起步骤后才能应用。" : canEdit ? "预览不会续跑；确认应用后继续执行剩余步骤" : "查看此运行使用的计划。"}
        </span>
        {catalogsLoading && (
          <span className="text-xs text-secondary">正在加载助手和交付类型…</span>
        )}
        {catalogsError !== null && (
          <span role="status" className="text-xs text-failed">
            {catalogsError}
          </span>
        )}
      </header>
      {proposalApplied && previewError && <p role="alert" className="px-4 text-xs text-failed">{previewError}</p>}
      <RunPlanRevisions client={client} run={effectiveRun} onToggle={setShowRevisions} applyAvailable={canEdit && !hasSuspendedStep && !dirty && !applying}
        onProposalApplied={() => {
          setProposalApplied(true)
          setPreviewState(null)
          void handleReloadBaseline({ expectNonPaused: true })
        }}
        onEditProposal={canEdit && !dirty ? proposal => {
          setShowRevisions(false)
          handleSourceChange(proposal.after)
          setModelOverrides(proposal.proposal.patch.node_models ?? {})
        } : undefined}/>
      {!showRevisions && (revisionSource === null ? (
        <RunPlanReadError
          error={baselineError}
          retrying={reloadingBaseline}
          onRetry={typeof client.getRunView === 'function' ? () => void handleReloadBaseline() : undefined}
          onBack={() => void handleRequestClose()}
        />
      ) : (
        <>
          {groupedSteps && (
            <section className="border-b border-subtle bg-raised px-4 py-2 text-xs" aria-label="运行步骤概览">
              <div className="u2-grid">
                <div>
                  <h2 className="font-medium text-secondary">已完成（只读 · {groupedSteps.completed.length}）</h2>
                  {groupedSteps.completed.length === 0 ? (
                    <p className="mt-1 text-secondary">暂无已执行步骤</p>
                  ) : (
                    <ul className="mt-1 space-y-1">
                      {groupedSteps.completed.map(step => (
                        <li key={step.nodeId}>
                          <button
                            type="button"
                            className={`workflow-library-item w-full rounded-[8px] border border-subtle px-2 py-1 ${selectedNodeId === step.nodeId ? 'is-selected' : ''}`}
                            onClick={() => setSelectedNodeId(step.nodeId)}
                          >
                            <span className="workflow-library-item-name whitespace-normal break-words">{step.title}</span>
                            <span className="workflow-library-item-meta">
                              {STEP_STATUS_LABELS[step.status]} · 只读{step.suspended ? ' · 当前挂起' : ''}
                            </span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
                <div>
                  <h2 className="font-medium text-secondary">下一步（{groupedSteps.next.length}）</h2>
                  {groupedSteps.next.length === 0 ? (
                    <p className="mt-1 text-secondary">无待启动的下一步</p>
                  ) : (
                    <ul className="mt-1 space-y-1">
                      {groupedSteps.next.map(step => (
                        <li key={step.nodeId}>
                          <button
                            type="button"
                            className={`workflow-library-item w-full rounded-[8px] border border-subtle px-2 py-1 ${selectedNodeId === step.nodeId ? 'is-selected' : ''}`}
                            onClick={() => setSelectedNodeId(step.nodeId)}
                          >
                            <span className="workflow-library-item-name whitespace-normal break-words">{step.title}</span>
                            <span className="workflow-library-item-meta">{step.agentName} · 可调整</span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
                <div>
                  <h2 className="font-medium text-secondary">可调整（后续 · {groupedSteps.adjustable.length}）</h2>
                  {groupedSteps.adjustable.length === 0 ? (
                    <p className="mt-1 text-secondary">无更多后续步骤</p>
                  ) : (
                    <ul className="mt-1 space-y-1">
                      {groupedSteps.adjustable.map(step => (
                        <li key={step.nodeId}>
                          <button
                            type="button"
                            className={`workflow-library-item w-full rounded-[8px] border border-subtle px-2 py-1 ${selectedNodeId === step.nodeId ? 'is-selected' : ''}`}
                            onClick={() => setSelectedNodeId(step.nodeId)}
                          >
                            <span className="workflow-library-item-name whitespace-normal break-words">{step.title}</span>
                            <span className="workflow-library-item-meta">{step.agentName} · 可调整</span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            </section>
          )}
          <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
            <WorkflowEditor
              mode="run-review"
              source={activeSource ?? revisionSource}
              diagnostics={preview?.diagnostics ?? []}
              agents={agents}
              contracts={contracts}
              disabled={!canEdit || applied !== null || applying}
              onChange={handleSourceChange}
              nodeStatuses={nodeStatuses}
              scope={{workspaceId, draftId: workflowPatchId}}
              selectedNodeId={selectedNodeId}
              onSelectNodeChange={setSelectedNodeId}
              focusIssueSignal={focusIssueSignal}
            />
          </div>
          {canEdit && <section className="relative z-10 max-h-[45vh] shrink-0 overflow-y-auto border-t border-subtle bg-raised px-4 py-3">
            {applied !== null ? (
              <div className="rounded-[10px] border border-completed bg-base p-3">
                <p className="text-xs text-completed">{patchResultMessage(applied)}</p>
                <button
                  type="button"
                  className="editor-button mt-2 border-accent text-accent"
                  onClick={() => void onClose()}
                >
                  返回观察
                </button>
              </div>
            ) : (
              <>
                {futureNodes.length > 0 && modelChoices.length > 0 && (
                  <details className="mb-2 text-xs">
                    <summary className="cursor-pointer">选择后续步骤的模型</summary>
                    <div className="flex flex-wrap gap-2 py-2">
                      {futureNodes.map(node => (
                        <label key={node.node_id} className="flex flex-col gap-1">
                          {node.node_id} · {node.task_contract.objective.length > 60
                            ? `${node.task_contract.objective.slice(0, 59)}…` : node.task_contract.objective}
                          <select className="editor-input" disabled={applying} value={modelOverrides[node.node_id] ? JSON.stringify(modelOverrides[node.node_id]) : ''}
                            onChange={event => {
                              const value = event.target.value
                              applyIntent.current = null
                              setModelOverrides(previous => {
                                const next = {...previous}
                                if (value) next[node.node_id] = JSON.parse(value)
                                else delete next[node.node_id]
                                return next
                              })
                              setPreviewState(null)
                              setRiskAcknowledged(false)
                            }}>
                            <option value="">沿用原配置</option>
                            {modelChoices.map(({model, configured}) => <option key={JSON.stringify(model)} value={JSON.stringify(model)} disabled={!configured}>
                              {model.provider_id}/{model.model_id}{configured ? '' : '（未配置凭证）'}
                            </option>)}
                          </select>
                        </label>
                      ))}
                    </div>
                  </details>
                )}
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    className="editor-button border-accent text-accent"
                    disabled={previewing || applying || reloadingBaseline}
                    onClick={() => void handlePreview()}
                  >
                    {previewing ? '正在校验…' : '预览后续步骤调整'}
                  </button>
                  {versionConflict && typeof client.getRunView === 'function' && (
                    <button
                      type="button"
                      className="editor-button border-blocked text-blocked"
                      disabled={reloadingBaseline || previewing || applying}
                      onClick={() => void handleReloadBaseline()}
                    >
                      {reloadingBaseline ? '正在读取基线…' : '重新读取基线'}
                    </button>
                  )}
                  {preview !== null && preview.valid && (
                    <>
                      {preview.risk?.level === 'elevated' && (
                        <label className="flex items-center gap-1.5 text-xs text-blocked">
                          <input
                            type="checkbox"
                            checked={riskAcknowledged}
                            onChange={(event) => setRiskAcknowledged(event.target.checked)}
                          />
                          我已知晓上述风险
                        </label>
                      )}
                      <button
                        type="button"
                        className={`editor-button ${
                          preview.risk?.level === 'elevated'
                            ? 'border-blocked text-blocked'
                            : 'border-accent text-accent'
                        }`}
                        disabled={hasSuspendedStep || !canApplyPatch(preview, riskAcknowledged) || applying}
                        onClick={() => void handleApply()}
                      >
                        {applying
                          ? '正在应用…'
                          : preview.execution_node_ids.length > 0
                            ? '应用调整并继续执行'
                            : '应用调整并结束运行'}
                      </button>
                      <button
                        type="button"
                        className="editor-button"
                        disabled={applying}
                        onClick={() => {
                          setPreviewState(null)
                          setRiskAcknowledged(false)
                        }}
                      >
                        暂不续跑，继续调整
                      </button>
                    </>
                  )}
                </div>
                {previewError !== null && (
                  <p
                    role="alert"
                    className="mt-2 rounded-[8px] border border-blocked px-2 py-1 text-xs text-failed"
                  >
                    {previewError}
                  </p>
                )}
                {preview !== null && !preview.valid && (
                  <div className="mt-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <p className="text-xs text-secondary">后续步骤校验未通过：</p>
                      {preview.diagnostics.length > 0 && (
                        <button
                          type="button"
                          className="workflow-link-button"
                          onClick={() => setFocusIssueSignal(signal => signal + 1)}
                        >
                          查看并定位问题
                        </button>
                      )}
                    </div>
                    {preview.diagnostics.length === 0 ? (
                      <p className="mt-1 text-xs text-failed">未提供具体诊断。</p>
                    ) : <WorkflowDiagnostics diagnostics={preview.diagnostics} />}
                  </div>
                )}
                {preview !== null && preview.valid && (
                  <div className="mt-2 rounded-[10px] border border-subtle bg-base p-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="rounded-[8px] border border-completed px-2 py-0.5 text-xs text-completed">
                        校验通过
                      </span>
                      {preview.risk !== null && (
                        <span
                          className={`rounded-[8px] border px-2 py-0.5 text-xs ${
                            preview.risk.level === 'elevated'
                              ? 'border-blocked text-blocked'
                              : 'border-completed text-completed'
                          }`}
                        >
                          {preview.risk.level === 'elevated' ? '需确认的风险' : '低风险'}
                        </span>
                      )}
                      <span className="text-xs text-secondary">
                        {preview.execution_node_ids.length > 0
                          ? '仅预览，当前仍保持暂停；确认后将保留已执行步骤并继续运行剩余步骤。'
                          : '仅预览，当前仍保持暂停；无剩余步骤，确认后本次运行将收尾结束。'}
                      </span>
                    </div>
                    <ul className="mt-2 flex flex-col gap-1">
                      {diffSummaryLines(preview.diff).map((line) => (
                        <li key={line.label} className="text-xs">
                          <span className="text-secondary">{line.label}</span>
                          {line.value !== null && (
                            <span className="ml-1 font-mono">{line.value}</span>
                          )}
                        </li>
                      ))}
                      <li className="text-xs">
                        <span className="text-secondary">执行节点</span>
                        <span className="ml-1 font-mono">
                          {preview.execution_node_ids.length > 0
                            ? preview.execution_node_ids.join(', ')
                            : '（空）'}
                        </span>
                      </li>
                      <li className="text-xs">
                        <span className="text-secondary">保留已执行步骤</span>
                        <span className="ml-1 font-mono">
                          {preview.past_node_ids.length > 0
                            ? preview.past_node_ids.join(', ')
                            : '（空）'}
                        </span>
                      </li>
                    </ul>
                    {preview.risk?.level === 'elevated' && preview.risk.reasons.length > 0 && (
                      <ul className="mt-2 flex flex-col gap-0.5">
                        {preview.risk.reasons.map((reason) => (
                          <li key={reason} className="text-xs text-blocked">
                            {RISK_REASON_LABELS[reason] ?? <span className="font-mono">{reason}</span>}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
                {applyError !== null && (
                  <div role="alert" className="mt-2 rounded-[8px] border border-blocked px-2 py-1">
                    <p className="text-xs text-failed">{applyError}</p>
                    {applyDiagnostics.length > 0 && (
                      <WorkflowDiagnostics diagnostics={applyDiagnostics} />
                    )}
                  </div>
                )}
              </>
            )}
          </section>}
        </>
      ))}
      <LeaveGuardDialog
        open={guardOpen}
        title="放弃未应用的补丁编辑？"
        description="当前对工作流待定节点的修改尚未应用；离开后这些修改与预览都会丢失。"
        discardLabel="放弃修改"
        stayLabel="留在此页"
        onDiscard={() => settleLeave(true)}
        onStay={() => settleLeave(false)}
      />
    </main>
  )
}
