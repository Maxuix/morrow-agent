import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type {
  AgentDefinitionViewWire,
  ArtifactContractCatalogWire,
  ProviderCatalogWire,
  SkillCatalogWire,
  ToolCatalogWire,
  WorkflowDefinitionSourceWire,
  WorkflowDefinitionViewWire,
  WorkflowDraftDiagnosticWire,
  WorkflowDraftViewWire,
} from '../api/types'
import type { DirtyGuard } from '../state/navigation'
import { createBrowserSafeStorage } from '../state/storage'
import { WorkflowDraftController } from '../state/workflowDraft'
import { DefinitionLifecycle } from './DefinitionLifecycle'
import { TemplateDraftGenerator, PlannerExplanation } from './TemplateDraftGenerator'
import { LeaveGuardDialog, useLeaveGuard, useLeavePrompt } from './management/LeaveGuard'
import { WorkflowEditor } from './WorkflowEditor'
import { WorkflowLibrary } from './editor/WorkflowLibrary'
import { PublishReview } from './editor/PublishReview'
import { safeErrorMessage } from './editor/diagnostics'
import { buildReadOnlyTemplateSteps, summarizeWorkflowTemplate } from './editor/display'
import { CopyButton } from './lib/markdownParts'
import { formatWorkflowDisplay } from './lib/presets'
import { OrchestrationSettings } from './OrchestrationSettings'
import {
  cloneWorkflowSource,
  commandId,
  draftId,
  draftStalenessBlocksFreeze,
  newSingleNodeWorkflow,
  sourceFromRevision,
  structuralDiff,
} from './lib/editor'

interface EditorCatalogs {
  providers: ProviderCatalogWire[]
  active_model: { provider_id: string; model_id: string } | null
  skills: SkillCatalogWire[]
  tools: ToolCatalogWire[]
  contracts: ArtifactContractCatalogWire[]
}

const EMPTY_CATALOGS: EditorCatalogs = {
  providers: [],
  active_model: null,
  skills: [],
  tools: [],
  contracts: [],
}

function generatedDefinitionId(): string {
  return `workflow_${crypto.randomUUID().replaceAll('-', '_').slice(0, 16)}`
}

function selectedDraftStorageKey(workspaceId: string | null | undefined): string {
  return `morrow.editor.draft.${workspaceId ?? ''}`
}

function outgoingTargetCounts(edges: WorkflowDefinitionSourceWire['edges']): Map<string, number> {
  const targets = new Map<string, Set<string>>()
  for (const edge of edges) {
    let seen = targets.get(edge.from_node_id)
    if (seen === undefined) {
      seen = new Set<string>()
      targets.set(edge.from_node_id, seen)
    }
    seen.add(edge.to_node_id)
  }
  return new Map(Array.from(targets, ([id, set]) => [id, set.size]))
}

/**
 * Omit redundant "前置：…" on a strictly linear step so simple sequential
 * templates read cleanly while forks, parallels, joins, missing refs, and
 * cycles still surface their explicit prerequisites.
 */
function shouldOmitSerialDependency(
  steps: ReturnType<typeof buildReadOnlyTemplateSteps>,
  index: number,
  outgoingCounts: ReadonlyMap<string, number>,
): boolean {
  const current = steps[index]
  if (current === undefined || current.hasCycle || current.parallelCount !== 1) return false
  if (current.predecessors.length !== 1) return false
  const solePredecessor = current.predecessors[0]!
  if (solePredecessor.missing) return false
  const prev = index > 0 ? steps[index - 1] : undefined
  if (prev === undefined) return false
  return (
    prev.step.nodeId === solePredecessor.nodeId &&
    prev.parallelCount === 1 &&
    prev.layer === current.layer - 1 &&
    outgoingCounts.get(solePredecessor.nodeId) === 1
  )
}

export function EditorShell({
  client,
  onManageTools,
  onManageAgents,
  registerGuard,
}: {
  client: ApiClient
  onManageTools?: () => void
  onManageAgents?: () => void
  registerGuard?: (guard: DirtyGuard) => () => void
}) {
  const [agents, setAgents] = useState<AgentDefinitionViewWire[]>([])
  const [workflows, setWorkflows] = useState<WorkflowDefinitionViewWire[]>([])
  const [drafts, setDrafts] = useState<WorkflowDraftViewWire[]>([])
  const [catalogs, setCatalogs] = useState<EditorCatalogs>(EMPTY_CATALOGS)
  const [selectedWorkflowId, setSelectedWorkflowId] = useState<string | null>(null)
  const [libraryOpen, setLibraryOpen] = useState(false)
  const [creationMode, setCreationMode] = useState<'blank' | 'from-task'>('blank')
  const [policyDirty, setPolicyDirty] = useState(false)
  const [targetId, setTargetId] = useState(generatedDefinitionId)
  const [targetName, setTargetName] = useState('新建工作流')
  const [baseSource, setBaseSource] = useState<WorkflowDefinitionSourceWire | null>(null)
  const [more, setMore] = useState({ agents: false, workflows: false, drafts: false })
  const [agentsLoaded, setAgentsLoaded] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [freezeDiagnostics, setFreezeDiagnostics] = useState<WorkflowDraftDiagnosticWire[]>([])
  const [focusIssueSignal, setFocusIssueSignal] = useState(0)
  const [focusEditorSignal, setFocusEditorSignal] = useState(0)
  const draftLoadEpoch = useRef(0)
  const focusDraftOnOpenRef = useRef(false)
  const freezeCommand = useRef<string | null>(null)
  const freezeInFlight = useRef(false)
  const cloneInFlight = useRef(false)
  const draftIntent = useRef<{
    sourceKey: string
    draftId: string
    commandId: string
    revision?: number
  } | null>(null)
  const [controller] = useState(() => new WorkflowDraftController(client))
  const [safeStorage] = useState(() => createBrowserSafeStorage('session'))
  const controllerState = useSyncExternalStore(
    controller.subscribe,
    controller.getState,
    controller.getState,
  )
  const { open: guardOpen, confirmLeave: promptLeave, settle: settleLeave } = useLeavePrompt()

  const draft = controllerState.serverSnapshot
  const localSource = controllerState.localSource
  const dirty = controller.dirty
  const saving = busy || controllerState.saveState === 'saving' || controllerState.saveState === 'scheduled'

  useLeaveGuard(registerGuard, dirty || policyDirty, promptLeave)

  useEffect(() => { controller.activate(); return () => controller.dispose() }, [controller])

  async function refresh() {
    try {
      const [nextAgents, nextWorkflows, nextDrafts, nextCatalogs] = await Promise.all([
        client.listAgentDefinitions(),
        client.listWorkflowDefinitions(),
        client.listWorkflowDrafts(),
        client.editorCatalogs(),
      ])
      setMore({
        agents: nextAgents.length === 100,
        workflows: nextWorkflows.length === 100,
        drafts: nextDrafts.length === 100,
      })
      setAgents(nextAgents)
      setAgentsLoaded(true)
      setWorkflows(nextWorkflows)
      setDrafts(nextDrafts)
      setCatalogs(nextCatalogs)
      const draftKey = selectedDraftStorageKey(client.workspaceId)
      const requested = safeStorage.getItem(draftKey)
      if (requested !== null && controller.getState().scope?.draftId !== requested) {
        void loadDraft(requested, nextWorkflows, nextWorkflows.length === 100)
      }

    } catch (error: unknown) {
      setMessage(safeErrorMessage(error, '助手目录加载失败'))
    }
  }

  useEffect(() => {
    void refresh()
  }, [])

  const selectedWorkflow = workflows.find(
    item => item.workflow_definition_id === selectedWorkflowId,
  )
  const sourceRevision = Math.max(0, ...workflows.map(item => item.source_revision ?? 0))

  async function loadMore(kind: 'agents' | 'workflows' | 'drafts') {
    try {
      if (kind === 'agents') {
        const page = await client.listAgentDefinitions(agents.at(-1)?.definition_id)
        setAgents(old => [...old, ...page])
        setMore(old => ({ ...old, agents: page.length === 100 }))
      }
      if (kind === 'workflows') {
        const page = await client.listWorkflowDefinitions(workflows.at(-1)?.workflow_definition_id)
        setWorkflows(old => [...old, ...page])
        setMore(old => ({ ...old, workflows: page.length === 100 }))
      }
      if (kind === 'drafts') {
        const page = await client.listWorkflowDrafts(drafts.at(-1)?.draft.draft_id)
        setDrafts(old => [...old, ...page])
        setMore(old => ({ ...old, drafts: page.length === 100 }))
      }
    } catch (error: unknown) {
      setMessage(safeErrorMessage(error, '目录加载失败'))
    }
  }

  function rememberDraft(value: WorkflowDraftViewWire) {
    setDrafts(current => [
      value,
      ...current.filter(item => item.draft.draft_id !== value.draft.draft_id),
    ])
  }

  async function saveSource() {
    if (localSource === null || draft === null) return
    const saved = await controller.saveNow()
    if (!saved.ok) {
      setMessage('请先解决草稿保存问题，再更新模板配置。')
      return
    }
    const state = controller.getState()
    if (state.serverSnapshot === null || state.localSource === null) return
    setBusy(true)
    try {
      const workflow = await findWorkflow(state.localSource.workflow_definition_id)
      await client.writeWorkflowSource(
        state.localSource,
        workflow?.source_revision ?? sourceRevision,
        commandId('workflow_source'),
        workflow === undefined,
      )
      await refresh()
      setMessage('模板配置已更新。')
    } catch (error: unknown) {
      setMessage(safeErrorMessage(error, '更新模板配置失败'))
    } finally {
      setBusy(false)
    }
  }

  async function findWorkflow(definitionId: string, list = workflows, hasMore = more.workflows) {
    const cached = list.find(item => item.workflow_definition_id === definitionId)
    if (cached !== undefined || !hasMore) return cached
    try {
      return await client.getWorkflowDefinition(definitionId)
    } catch (error: unknown) {
      if (error instanceof ApiError && error.status === 404) return undefined
      throw error
    }
  }

  function showDraft(value: WorkflowDraftViewWire, workflowList = workflows) {
    draftLoadEpoch.current += 1
    if (controller.getState().scope?.draftId !== value.draft.draft_id) {
      draftIntent.current = null
      freezeCommand.current = null
    }
    setMessage(null)
    safeStorage.setItem(selectedDraftStorageKey(client.workspaceId), value.draft.draft_id)
    const workflow = workflowList.find(
      item => item.workflow_definition_id === value.draft.source.workflow_definition_id,
    )
    setSelectedWorkflowId(value.draft.source.workflow_definition_id)
    setLibraryOpen(false)
    if (focusDraftOnOpenRef.current) {
      focusDraftOnOpenRef.current = false
      setFocusEditorSignal(signal => signal + 1)
    }
    controller.load(
      { workspaceId: client.workspaceId ?? value.draft.workspace_id, draftId: value.draft.draft_id },
      value,
    )
    setFreezeDiagnostics([])
    setBaseSource(
      workflow?.published_revision === null || workflow === undefined
        ? null
        : sourceFromRevision(workflow.published_revision),
    )
  }

  async function loadDraft(id: string, workflowList = workflows, hasMore = more.workflows) {
    const epoch = ++draftLoadEpoch.current
    setMessage('正在读取服务器草稿…')
    try {
      const latest = await client.getWorkflowDraft(id)
      const workflow = await findWorkflow(latest.draft.source.workflow_definition_id, workflowList, hasMore)
      if (epoch !== draftLoadEpoch.current) return
      showDraft(latest, workflow ? [workflow] : workflowList)
    } catch (error: unknown) {
      if (epoch !== draftLoadEpoch.current) return
      const key = selectedDraftStorageKey(client.workspaceId)
      if (error instanceof ApiError && error.status === 404 && safeStorage.getItem(key) === id) {
        safeStorage.removeItem(key)
      }
      setMessage(safeErrorMessage(error, '读取草稿失败'))
    }
  }

  async function checkDraft() {
    if (draft === null) return
    if (controller.dirty) {
      setBusy(true)
      try {
        const saved = await controller.saveNow()
        setMessage(saved.ok ? '草稿已保存并检查。' : '检查未完成；请先处理保存问题。')
      } finally {
        setBusy(false)
      }
      return
    }
    setBusy(true)
    try {
      const latest = await client.getWorkflowDraft(draft.draft.draft_id)
      const outcome = controller.observeServer(latest, draft)
      if (outcome === 'conflict') {
        setMessage('服务器版本已变化，本地内容仍保留。')
      } else if (outcome === 'matched') {
        setMessage('已重新读取草稿并更新检查结果。')
      }
    } catch (error: unknown) {
      setMessage(safeErrorMessage(error, '草稿检查失败'))
    } finally {
      setBusy(false)
    }
  }

  async function reconcileDraft() {
    const scope = controller.scope
    setBusy(true)
    const result = await controller.reconcile()
    setBusy(false)
    if (controller.scope !== scope && result === 'failed') return
    setMessage(result === 'matched'
      ? '已核对服务器结果，保存状态已恢复。'
      : result === 'conflict'
        ? '服务器版本与本地修改不同；本地内容仍保留。'
        : '无法核对服务器结果，请稍后重试。')
  }

  async function useServerVersion() {
    if (draft === null || controller.getState().externalDrift === null) return
    const value = draft
    const scope = controller.scope
    const generation = controller.getState().editGeneration
    setBusy(true)
    try {
      const latest = await client.getWorkflowDraft(value.draft.draft_id)
      if (controller.scope !== scope || controller.getState().editGeneration !== generation) return
      showDraft(latest)
      setMessage('已采用服务器版本并放弃本地修改。')
    } catch (error: unknown) {
      setMessage(safeErrorMessage(error, '读取服务器版本失败'))
    } finally {
      setBusy(false)
    }
  }

  function createNewDraftFromCurrent() {
    if (draft === null) return
    const original = draft.draft.source
    focusDraftOnOpenRef.current = true
    return saveNewDraft(cloneWorkflowSource(original, original.workflow_definition_id, original.name))
  }

  async function saveNewDraft(source: WorkflowDefinitionSourceWire) {
    if (busy || cloneInFlight.current) return
    const epoch = draftLoadEpoch.current
    const sourceKey = JSON.stringify(source)
    const previous = draftIntent.current
    const intent = previous?.sourceKey === sourceKey ? previous : {
      sourceKey, draftId: draftId(), commandId: commandId('draft_create'),
    }
    draftIntent.current = intent
    cloneInFlight.current = true
    setBusy(true)
    setMessage(null)
    const open = (value: WorkflowDraftViewWire, notice: string) => {
      rememberDraft(value)
      if (draftLoadEpoch.current !== epoch) return
      draftIntent.current = null
      showDraft(value)
      setMessage(notice)
    }
    try {
      intent.revision ??= (await findWorkflow(source.workflow_definition_id))?.source_revision ?? sourceRevision
      const value = await client.createWorkflowDraft(source, intent.revision, intent.commandId, intent.draftId)
      open(value, '新草稿已创建。')
    } catch (failure) {
      if (intent.revision !== undefined && failure instanceof ApiError &&
        (failure.status === 0 || failure.status >= 500)) {
        const saved = await client.getWorkflowDraft(intent.draftId).catch(() => null)
        if (saved) open(saved, '已核对新草稿的创建结果。')
        else if (draftLoadEpoch.current === epoch) setMessage('草稿创建结果待核对。可重试以核对同一份草稿。')
        return
      }
      if (draftLoadEpoch.current === epoch) {
        draftIntent.current = null
        setMessage(safeErrorMessage(failure, '创建草稿失败'))
        if (failure instanceof ApiError && (failure.status === 409 || failure.status === 412)) await refresh()
      }
    } finally {
      cloneInFlight.current = false
      setBusy(false)
    }
  }

  async function leaveDraft(action: () => void) {
    if (!dirty) {
      action()
      return
    }
    if (await promptLeave()) action()
  }

  function chooseWorkflow(value: WorkflowDefinitionViewWire) {
    void leaveDraft(() => {
      draftLoadEpoch.current += 1
      draftIntent.current = null
      freezeCommand.current = null
      safeStorage.removeItem(selectedDraftStorageKey(client.workspaceId))
      setSelectedWorkflowId(value.workflow_definition_id)
      setLibraryOpen(false)
      controller.clear()
      setFreezeDiagnostics([])
      const copy = value.origin === 'builtin' || value.revoked
      const display = formatWorkflowDisplay(value)
      setTargetId(copy ? generatedDefinitionId() : value.workflow_definition_id)
      setTargetName(copy ? `${display.name} 副本` : display.name)
      setBaseSource(null)
      setMessage(null)
    })
  }

  function chooseDraft(value: WorkflowDraftViewWire) {
    void leaveDraft(() => loadDraft(value.draft.draft_id))
  }

  function chooseBlank() {
    void leaveDraft(() => {
      draftLoadEpoch.current += 1
      draftIntent.current = null
      freezeCommand.current = null
      safeStorage.removeItem(selectedDraftStorageKey(client.workspaceId))
      setSelectedWorkflowId(null)
      setLibraryOpen(false)
      controller.clear()
      setTargetId(generatedDefinitionId())
      setTargetName('新建工作流')
      setBaseSource(null)
      setFreezeDiagnostics([])
      setMessage(null)
    })
  }

  async function createDraft() {
    setMessage(null)
    const version = agents.find(item => item.published_version !== null)?.published_version
    let source: WorkflowDefinitionSourceWire
    const template = selectedWorkflow?.published_revision
      ? sourceFromRevision(selectedWorkflow.published_revision) ?? selectedWorkflow.source
      : selectedWorkflow?.source
    if (selectedWorkflow && !template) {
      setMessage('无法读取此模板的配置。')
      return
    }
    if (template) {
      source = cloneWorkflowSource(template, targetId, targetName)
    } else if (version !== null && version !== undefined) {
      source = newSingleNodeWorkflow(targetId, targetName, version)
    } else {
      setMessage('请先创建并发布至少一个助手模板。')
      return
    }
    focusDraftOnOpenRef.current = true
    await saveNewDraft(source)
  }

  async function freeze() {
    if (draft === null || busy || freezeInFlight.current) return
    freezeInFlight.current = true
    setBusy(true)
    let latest: WorkflowDraftViewWire | null = null
    try {
      const saved = await controller.saveNow()
      if (!saved.ok) {
        setMessage('发布前必须先保存最新修改；本地内容仍保留。')
        return
      }
      latest = controller.getState().serverSnapshot
      if (latest === null) return
      if (latest.draft.status !== 'valid' || draftStalenessBlocksFreeze(latest.stale_reasons)) {
        setMessage('当前草稿尚未满足发布条件；请先处理检查问题或目录变化。')
        return
      }
      const freezeKey = freezeCommand.current ?? commandId('draft_freeze')
      freezeCommand.current = freezeKey
      setMessage('正在发布…')
      const value = await client.freezeWorkflowDraft(
        latest.draft.draft_id,
        latest.draft.row_version,
        freezeKey,
      )
      rememberDraft(value.workflow_draft)
      showDraft(value.workflow_draft)
      freezeCommand.current = null
      setFreezeDiagnostics([])
      setMessage('版本已发布。')
      await refresh()
    } catch (error: unknown) {
      if (error instanceof ApiError) setFreezeDiagnostics(error.diagnostics)
      if (error instanceof ApiError && error.status === 0) {
        try {
          const readback = await client.getWorkflowDraft(latest?.draft.draft_id ?? draft.draft.draft_id)
          if (readback.draft.status === 'frozen' && readback.draft.frozen_workflow_revision_id !== null) {
            rememberDraft(readback)
            showDraft(readback)
            freezeCommand.current = null
            setFreezeDiagnostics([])
            setMessage('版本已发布。')
            await refresh()
            return
          }
        } catch {
          // Keep the same command identity for an explicit later retry/readback.
        }
        setMessage('发布结果未知；已读取失败，保留本地内容，请稍后核对服务器状态。')
      } else {
        setMessage(safeErrorMessage(error, '发布版本失败'))
      }
    } finally {
      setBusy(false)
      freezeInFlight.current = false
    }
  }

  const revisionDiff = useMemo(
    () => structuralDiff(baseSource, localSource),
    [baseSource, localSource],
  )
  const currentMessage = message ?? controllerState.message
  const draftSelection = draftLoadEpoch.current

  const selectedSummary = selectedWorkflow
    ? summarizeWorkflowTemplate(selectedWorkflow, agents, agentsLoaded)
    : null
  const isReadOnlyTemplate = selectedWorkflow
    ? selectedWorkflow.origin === 'builtin' || selectedWorkflow.revoked
    : false
  const selectedSteps = selectedSummary?.source
    ? buildReadOnlyTemplateSteps(selectedSummary.source, agents)
    : []
  const selectedOutgoingCounts = selectedSummary?.source
    ? outgoingTargetCounts(selectedSummary.source.edges)
    : new Map<string, number>()

  return (
    <main className="workflow-editor-shell min-h-0 flex-1" onKeyDown={event => {
      if (event.key === 'Escape' && libraryOpen) setLibraryOpen(false)
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's' && draft !== null) {
        event.preventDefault()
        if (!busy && !event.nativeEvent.isComposing) void checkDraft()
      }
    }}>
      <WorkflowLibrary
        open={libraryOpen}
        drafts={drafts}
        workflows={workflows}
        selectedDraftId={draft?.draft.draft_id ?? null}
        selectedWorkflowId={selectedWorkflowId}
        more={more}
        onToggle={() => setLibraryOpen(value => !value)}
        onNew={chooseBlank}
        onDraft={chooseDraft}
        onWorkflow={chooseWorkflow}
        onLoadMore={kind => { void loadMore(kind) }}
        onManageAgents={onManageAgents}
        onManageTools={onManageTools}
      />
      <div className="workflow-editor-content min-h-0">
        {draft === null || localSource === null ? (
          <section className="workflow-landing-page u2-form">
            {selectedWorkflow && selectedSummary ? (
              <>
                <div className="workflow-landing-header">
                  <div className="flex flex-wrap items-center gap-2">
                    <button type="button" className="editor-button" onClick={chooseBlank}>
                      返回模板列表
                    </button>
                    <h2 className="workflow-landing-title">{selectedSummary.name}</h2>
                    <span className="workflow-status-pill">
                      {selectedWorkflow.origin === 'builtin'
                        ? '内置原件 · 只读'
                        : selectedWorkflow.revoked
                          ? '已撤销 · 只读'
                          : '自定义模板'}
                    </span>
                    {selectedWorkflow.head && (
                      <span className="workflow-status-pill">
                        {selectedWorkflow.revoked ? '已撤销版本' : selectedWorkflow.head.enabled ? '已发布' : '已停用'}
                      </span>
                    )}
                  </div>
                  <button
                    type="button"
                    className="editor-button border-accent text-accent"
                    disabled={saving || targetId.trim() === '' || targetName.trim() === ''}
                    onClick={() => void createDraft()}
                  >
                    {isReadOnlyTemplate ? '创建可编辑副本' : '编辑模板'}
                  </button>
                </div>

                <section className="rounded-[10px] border border-subtle bg-raised p-3 text-xs" aria-label="模板摘要">
                  <p className="text-sm text-primary break-words">{selectedSummary.purpose}</p>
                  <div className="u2-grid mt-3 text-secondary">
                    <p>步骤数：{selectedSummary.stepCount === null ? '不可用' : `${selectedSummary.stepCount} 步`}</p>
                    <p>读写能力：{selectedSummary.capabilityLabel}</p>
                    <p className={selectedSummary.missingConditions.length > 0 ? 'text-blocked break-words' : 'text-completed'}>
                      缺失条件：{selectedSummary.missingConditions.length === 0 ? '无缺失条件' : selectedSummary.missingConditions.join('；')}
                    </p>
                  </div>
                </section>

                {selectedSummary.source && (
                  <section className="rounded-[10px] border border-subtle bg-raised p-3 text-xs" aria-label="模板步骤与权限">
                    <h3 className="text-sm font-medium text-primary">步骤与权限（只读查看）</h3>
                    <ul className="mt-2 space-y-2">
                      {selectedSteps.map(({ step, accessMode, predecessors, layer, parallelCount, hasCycle }, index) => {
                        const accessLabel = accessMode === 'write' ? '可写入工作区' : '只读'
                        const agentStatus = step.agentAvailability === 'available'
                          ? step.agentName
                          : `${step.agentName}（${step.agentAvailability === 'revoked' ? '已撤销' : step.agentAvailability === 'unpublished' ? '未发布' : '缺失'}）`
                        const stageLabel = hasCycle
                          ? null
                          : `第 ${layer + 1} 阶段${parallelCount > 1 ? ' · 同级可并行' : ''}`
                        const dependencyLabel =
                          predecessors.length === 0 || shouldOmitSerialDependency(selectedSteps, index, selectedOutgoingCounts)
                            ? null
                            : `前置：${predecessors.map(item => item.missing ? `${item.nodeId}（缺失）` : item.title).join('、')}`
                        return (
                          <li key={step.nodeId} className="rounded-[8px] border border-subtle bg-base p-2">
                            <div className="font-medium text-primary break-words">{step.fullTitle}</div>
                            <div className="mt-0.5 text-secondary break-words">
                              {[stageLabel, dependencyLabel, `助手：${agentStatus}`, `权限：${accessLabel}`]
                                .filter(Boolean)
                                .join(' · ')}
                            </div>
                          </li>
                        )
                      })}
                    </ul>
                  </section>
                )}

                {!isReadOnlyTemplate && (selectedWorkflow.head !== null || selectedWorkflow.source !== null) && (
                  <DefinitionLifecycle
                    key={selectedWorkflow.workflow_definition_id}
                    client={client}
                    kind="workflow"
                    id={selectedWorkflow.workflow_definition_id}
                    revision={selectedWorkflow.head?.row_version ?? 0}
                    enabled={selectedWorkflow.head?.enabled ?? false}
                    version={selectedWorkflow.head?.workflow_revision_id ?? null}
                    readOnly={false}
                    onRefresh={() => refresh()}
                  />
                )}

                <div className="u2-grid">
                  <Field label={isReadOnlyTemplate ? '副本名称' : '草稿名称'}>
                    <input aria-label="工作流名称" className="editor-input" value={targetName} onChange={event => setTargetName(event.target.value)} />
                  </Field>
                </div>
                <p className="text-xs text-secondary">
                  {isReadOnlyTemplate
                    ? '仅查看或返回不会创建草稿；点击“创建可编辑副本”将基于此模板新建独立副本，原内置模板保持只读。'
                    : '编辑时会从当前模板创建一份新草稿。'}
                </p>

                <details className="text-xs text-secondary">
                  <summary className="cursor-pointer">技术诊断信息</summary>
                  <div className="agent-tech-row mt-2">
                    <span className="font-mono break-all">
                      workflow_definition_id: {selectedWorkflow.workflow_definition_id}
                    </span>
                    <CopyButton text={selectedWorkflow.workflow_definition_id} label="复制技术 ID" />
                  </div>
                  {selectedWorkflow.head && <p className="mt-1 font-mono break-all">{selectedWorkflow.head.workflow_revision_id}</p>}
                  <Field label="工作流标识（definition_id）">
                    <input aria-label="Definition ID" className="editor-input font-mono" value={targetId} onChange={event => setTargetId(event.target.value)} />
                  </Field>
                </details>
                {currentMessage !== null && <p role="status" className="text-xs text-secondary">{currentMessage}</p>}
              </>
            ) : (
              <>
                <div className="workflow-landing-header">
                  <h2 className="workflow-landing-title">工作流模板</h2>
                  <div className="flex flex-wrap gap-2">
                    {onManageAgents && (
                      <button type="button" className="editor-button" onClick={onManageAgents}>
                        管理 Agent 预设
                      </button>
                    )}
                    {onManageTools && (
                      <button type="button" className="editor-button" onClick={onManageTools}>
                        管理技能与工具
                      </button>
                    )}
                  </div>
                </div>

                <section className="space-y-3" aria-label="可用模板与最近草稿">
                  {drafts.length > 0 && (
                    <div>
                      <h3 className="text-xs font-medium text-secondary">最近草稿</h3>
                      <div className="u2-grid mt-2">
                        {drafts.map(value => (
                          <button
                            key={value.draft.draft_id}
                            type="button"
                            className="editor-button flex w-full flex-col gap-1 rounded-[10px] p-3 text-left"
                            onClick={() => chooseDraft(value)}
                          >
                            <span className="flex w-full items-center justify-between gap-2">
                              <span className="workflow-library-item-name">{value.draft.source.name}</span>
                              <span className="shrink-0 text-xs text-accent" aria-hidden="true">打开 →</span>
                            </span>
                            <span className="workflow-library-item-meta">
                              {value.draft.status === 'frozen' ? '已发布 · 只读' : value.draft.status === 'invalid' ? '有阻断问题' : '草稿'} · {value.draft.source.nodes.length} 步
                            </span>
                          </button>
                        ))}
                      </div>
                      {more.drafts && (
                        <button type="button" className="editor-button mt-2" onClick={() => { void loadMore('drafts') }}>
                          加载更多草稿
                        </button>
                      )}
                    </div>
                  )}

                  <div>
                    <h3 className="text-xs font-medium text-secondary">可用模板</h3>
                    {workflows.length === 0 ? (
                      <p className="mt-2 rounded-[10px] border border-subtle bg-raised p-3 text-xs text-secondary">
                        当前还没有可用模板，请从下方选择“空白创建”或“按描述生成”。
                      </p>
                    ) : (
                      <div className="u2-grid mt-2">
                        {workflows.map(workflow => {
                          const summary = summarizeWorkflowTemplate(workflow, agents, agentsLoaded)
                          return (
                            <button
                              key={workflow.workflow_definition_id}
                              type="button"
                              className="editor-button flex w-full flex-col gap-1 rounded-[10px] p-3 text-left"
                              onClick={() => chooseWorkflow(workflow)}
                            >
                              <span className="flex w-full items-center justify-between gap-2">
                                <span className="workflow-library-item-name whitespace-normal break-words">
                                  {summary.name}
                                </span>
                                <span className="shrink-0 text-xs text-accent" aria-hidden="true">查看 →</span>
                              </span>
                              <span className="workflow-library-item-meta whitespace-normal break-words">
                                {summary.isBuiltin ? '内置原件 · 只读' : '自定义模板'} · {summary.stepCount === null ? '步骤未知' : `${summary.stepCount} 步`} · {summary.capabilityLabel}
                              </span>
                              <span className="text-xs text-secondary whitespace-normal break-words">
                                {summary.purpose}
                              </span>
                              {summary.missingConditions.length > 0 && (
                                <span className="text-xs text-blocked whitespace-normal break-words">
                                  缺失：{summary.missingConditions.join('；')}
                                </span>
                              )}
                            </button>
                          )
                        })}
                      </div>
                    )}
                    {more.workflows && (
                      <button type="button" className="editor-button mt-2" onClick={() => { void loadMore('workflows') }}>
                        加载更多模板
                      </button>
                    )}
                  </div>
                </section>

                <section aria-label="创建新模板">
                  <div className="workflow-mode-tabs" role="tablist" aria-label="模板创建方式">
                    <button
                      type="button"
                      role="tab"
                      id="workflow-mode-blank"
                      aria-selected={creationMode === 'blank'}
                      className={`editor-button${creationMode === 'blank' ? ' is-active' : ''}`}
                      onClick={() => setCreationMode('blank')}
                    >
                      空白创建
                    </button>
                    <button
                      type="button"
                      role="tab"
                      id="workflow-mode-from-task"
                      aria-selected={creationMode === 'from-task'}
                      className={`editor-button${creationMode === 'from-task' ? ' is-active' : ''}`}
                      onClick={() => setCreationMode('from-task')}
                    >
                      按描述生成
                    </button>
                  </div>

                  <section
                    role="tabpanel"
                    aria-labelledby="workflow-mode-blank"
                    className="workflow-mode-panel mt-3"
                    hidden={creationMode !== 'blank'}
                  >
                    <p className="workflow-path-desc">
                      从单节点空白草稿开始，手动在画布中添加步骤、设置连接与交付输出。
                    </p>
                    <div className="u2-grid">
                      <Field label="模板名称">
                        <input aria-label="空白模板名称" className="editor-input" value={targetName} onChange={event => setTargetName(event.target.value)} />
                      </Field>
                    </div>
                    <details className="text-xs text-secondary">
                      <summary className="cursor-pointer">技术诊断信息</summary>
                      <Field label="工作流标识（definition_id）">
                        <input aria-label="Definition ID" className="editor-input font-mono" value={targetId} onChange={event => setTargetId(event.target.value)} />
                      </Field>
                    </details>
                    <button
                      type="button"
                      className="editor-button mt-2 self-start border-accent text-accent"
                      disabled={saving || targetId.trim() === '' || targetName.trim() === ''}
                      onClick={() => void createDraft()}
                    >
                      创建空白草稿
                    </button>
                    {currentMessage !== null && <p role="status" className="mt-2 text-xs text-secondary">{currentMessage}</p>}
                  </section>

                  <section
                    role="tabpanel"
                    aria-labelledby="workflow-mode-from-task"
                    className="workflow-mode-panel mt-3"
                    hidden={creationMode !== 'from-task'}
                  >
                    <TemplateDraftGenerator
                      client={client}
                      definitionId={targetId}
                      activeModel={catalogs.active_model}
                      agents={agents}
                      hidePolicy
                      onDraft={value => {
                        rememberDraft(value)
                        focusDraftOnOpenRef.current = true
                        if (draftSelection === draftLoadEpoch.current) showDraft(value)
                      }}
                    />
                  </section>
                </section>

                <OrchestrationSettings client={client} onDirtyChange={setPolicyDirty} />
              </>
            )}
          </section>
        ) : (
          <>
            <PublishReview
              key={`publish:${draft.draft.draft_id}`}
              status={draft.draft.status}
              frozenRevisionId={draft.draft.frozen_workflow_revision_id}
              saveState={controllerState.saveState}
              checkState={controllerState.checkState}
              dirty={dirty}
              staleReasons={draft.stale_reasons}
              diagnostics={[...draft.draft.diagnostics, ...freezeDiagnostics]}
              busy={busy}
              unresolved={controllerState.unresolvedCommand !== null || controllerState.externalDrift !== null}
              serverVersionAvailable={controllerState.externalDrift !== null}
              message={currentMessage}
              onCheck={() => { void checkDraft() }}
              onUpdateDefinition={() => { void saveSource() }}
              onPublish={() => { void freeze() }}
              onReconcile={() => { void reconcileDraft() }}
              onUseServer={() => { void useServerVersion() }}
              onNewDraft={() => { void createNewDraftFromCurrent() }}
              onLocateIssues={() => setFocusIssueSignal(signal => signal + 1)}
            />
            {draft.draft.planner && <PlannerExplanation metadata={draft.draft.planner} edited={dirty || draft.draft.planner.source_hash !== draft.draft.source_hash} />}
            <WorkflowEditor
              key={draft.draft.draft_id}
              source={localSource}
              diagnostics={[...draft.draft.diagnostics, ...freezeDiagnostics]}
              agents={agents}
              contracts={catalogs.contracts}
              disabled={freezeInFlight.current || draft.draft.status === 'frozen' || draft.draft.status === 'rejected'}
              onChange={source => {
                freezeCommand.current = null
                setFreezeDiagnostics([])
                setMessage(null)
                controller.edit(source)
              }}
              scope={controllerState.scope ?? undefined}
              libraryOpen={libraryOpen}
              onToggleLibrary={() => setLibraryOpen(value => !value)}
              focusIssueSignal={focusIssueSignal}
              focusEditorSignal={focusEditorSignal}
            />
            <details key={`changes:${draft.draft.draft_id}`} className="border-t border-subtle px-4 py-2 text-xs"><summary className="cursor-pointer text-secondary">版本与变更详情 · {revisionDiff.length} 项</summary><ul className="u2-grid mt-2 max-h-40 overflow-y-auto">{revisionDiff.map(line => <li key={line.path} className="rounded-[8px] border border-subtle p-2 font-mono"><div className="text-secondary">{line.path}</div><div className="text-failed">− {line.before}</div><div className="text-completed">+ {line.after}</div></li>)}</ul></details>
          </>
        )}
      </div>
      <LeaveGuardDialog
        open={guardOpen}
        title={dirty ? '工作流草稿有未保存修改' : '编排策略有未保存修改'}
        description={dirty ? '离开前保存修改，或放弃未保存的修改。' : '离开将丢失尚未保存的编排策略更改。'}
        saveLabel="保存后离开"
        discardLabel="放弃未保存修改并离开"
        stayLabel="继续编辑"
        onSave={dirty ? () => { void controller.saveNow().then(result => { settleLeave(result.ok) }) } : undefined}
        onDiscard={() => { controller.discardLocal(); setPolicyDirty(false); settleLeave(true) }}
        onStay={() => settleLeave(false)}
      />
    </main>
  )
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return <label className="flex flex-col gap-1 text-xs text-secondary"><span>{label}</span>{children}</label>
}
