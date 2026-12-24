import { outcomeSummary } from './lib/outcomePresentation'
import { composerCommands } from './lib/composerCommands'
import { applyAssetCommand } from './knowledgeCommands'
import type { AppLocation } from '../state/navigation'
import { AttachmentDraftStorage, attachmentsCompatible, useAttachments } from '../state/attachments'
import { retryableLazy } from '../components/retryableLazy'
import { AttachmentComposer } from './AttachmentComposer'
import type { ChatSettings, ComputerWindowSelection } from '../api/settings'
import {
  ChatModelBody,
  ChatModelTrigger,
  ChatPermissionBody,
  ChatPermissionTrigger,
  ChatSettingsLoadError,
  useChatPermissions,
  useChatSettings,
} from './ChatSettingsBar'
import { Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ComponentProps, type ReactNode, type RefObject } from 'react'
import { ApiError, formatApiError, isAmbiguousApiError, type ApiClient } from '../api/client'
import { taskWorkflowAvailable, type ChatCapabilities, type InteractionInput, type RecoveryStatus, type StageFrame, type TaskAcceptanceCandidate } from '../api/chat'
import { isCredentialConfigured, type ApprovalWire, type SessionLineageWire, type SessionWire, type TaskRunWire, type WorkflowRunWire, type RunViewWire } from '../api/types'
import type { SyncStore } from '../state/sync'
import { admitChat, chatReceiptAccepted, ChatStore, DraftStorage, OutboxStorage, scheduleReplyPaint, SessionDraft } from '../state/chat'
import { ActivityStore, chatRunOwnerStatus, groupByRun, type ActivityRun, type ActivityState } from '../state/activity'
import { planningGenerationOf, TaskPlanStore } from '../state/taskPlan'
import type { WorkspaceSubscriptionCoordinator } from '../state/workspaceSubscriptions'
import { ChatMessage, Markdown } from './ChatMessage'
import { ActivityTimeline } from './ActivityTimeline'
import { ChatComposer, ComposerSelectionHost } from './ChatComposer'
import { applyTaskOutcomeAction, selectedAcceptanceTask, type TaskOutcomeAction } from './TaskOutcomeActions'
import { ChatAcceptanceBar } from './chat/ChatAcceptanceBar'
import { SessionExecutionBar } from './chat/SessionExecutionBar'
import { InlineApprovalCard } from './chat/InlineApprovalCard'
import { mergeApprovalViews, uniqueApprovals } from '../state/approvalDecision'
import { liveStageFrames } from './lib/stages'
import { editForkState } from './lib/messageActions'
import { buildTranscript, type TranscriptEntry } from './lib/transcript'
import { planRunTopologyDefault, workflowTarget } from './lib/taskPlan'
import { chatOperation, type ChatOperation } from './lib/chatOperations'
import {
executionAcceptsInput,
executionBusy,
executionControlTarget,
executionControls,
executionLabel,
executionStopTarget,
executionStopping,
executionTimingFrozen,
workflowPhaseLabel
} from './lib/execution'
import type { GuiPauseRequest } from '../api/contracts'
import { commandId } from './lib/editor'
import { INTERACTION_STATUS_LABELS, workflowStatusLabel } from './lib/labels'
const LazySessionActions = retryableLazy(() => import('./SessionActions').then(module => ({ default: module.SessionActions })))
import { isEvidenceTab, InspectorStore, type FileTarget, type InspectorKind, type InspectorTarget } from '../state/inspector'
import { FileBufferStore } from '../state/fileBuffer'
import { createBrowserSafeStorage, SafeStorage } from '../state/storage'
import {
  PendingOperationsStore,
  type PendingAttachmentClone,
  type PendingBusinessOperation,
} from '../state/pendingOperations'
import { ShellSidebarToggle } from './pages/PageScaffold'
import type { DirtyGuard } from '../state/navigation'
import { ChatColumns } from './inspector/ChatColumns'
import { InspectorHeaderButtons } from './inspector/HeaderButtons'
import { RecoveryBanner } from './RecoveryBanner'
import { UncertainMessageBar, WorkflowPickerPanel, WorkflowPlusMenuItem, WorkflowReferenceTag } from './chat/WorkflowReferenceTag'
import { ChatTranscript } from './chat/ChatTranscript'
import { useComposerSelection } from './chat/useComposerSelection'
import { resolveActiveTaskBinding } from './lib/composerSelection'

import { useChatExecutionControls } from './chat/useChatExecutionControls'

export type PlanHandoff = { workspaceId: string; sessionId: string; draftId: string | null }
const PLANNING_LABELS: Record<string, string> = {
  queued: '等待生成', running: '正在生成',
  succeeded: '已生成', failed: '生成失败', cancelled: '生成已取消', expired: '生成已过期',
}

const SESSION_STATES: Record<string, string> = {
  archived: '已归档', deleted: '已删除', needs_recovery: '待恢复', quarantined: '已隔离', read_only: '只读',
}

const WorkflowOperationCard = retryableLazy(() => import('./chat/WorkflowOperationCards').then(
  module => ({default: module.WorkflowOperationCard}),
))

/** Stable empty state for sessions whose Core does not advertise the activity stream. */
const NO_ACTIVITY: ActivityState = {status: 'offline', items: [], content: {}, activity_epoch: '', activity_sequence: 0}
const noopSubscribe = () => () => {}
function SessionComposer({draft, renderAccessories, ...props}: Omit<ComponentProps<typeof ChatComposer>,
  'text' | 'onText' | 'accessories'> & {
  draft: SessionDraft
  renderAccessories?: (text: string) => ReactNode
}) {
  const text = useSyncExternalStore(draft.subscribe, draft.getText)
  return <ChatComposer {...props} text={text} onText={draft.setText} accessories={renderAccessories?.(text)}/>
}

function SessionSelectionHost({
  draft,
  ...props
}: Omit<ComponentProps<typeof ComposerSelectionHost>, 'text' | 'onText'> & {
  draft: SessionDraft
}) {
  const text = useSyncExternalStore(draft.subscribe, draft.getText)
  return <ComposerSelectionHost {...props} text={text} onText={draft.setText} />
}

export function SessionChat({client, store, capabilities, sessionId, workspaceName, foreground = true, drafts, storage, planStore, planHandoff, inspector, fileBuffers, registerGuard, subscriptionCoordinator, pendingOperations, activeCoreInstanceId = null, onNew, onSettings, onWorkflowEdit, onSessionUpserted, onSessionMissing, onFork, onSelectSession, onNavigate, onPauseTurn}: {
  client: ApiClient; store: SyncStore; capabilities: ChatCapabilities; sessionId: string; workspaceName?: string; foreground?: boolean; drafts: DraftStorage; storage?: Storage
  planStore: TaskPlanStore
  planHandoff: RefObject<PlanHandoff | null>
  inspector: InspectorStore
  fileBuffers: FileBufferStore
  registerGuard?: (guard: DirtyGuard) => () => void
  subscriptionCoordinator?: WorkspaceSubscriptionCoordinator
  pendingOperations?: PendingOperationsStore
  activeCoreInstanceId?: string | null
  onSessionUpserted:(session:SessionWire)=>void
  onSessionMissing?: (workspaceId: string, sessionId: string) => void
  onFork:(child:SessionWire)=>void; onSelectSession:(sid:string)=>void
  onNew: () => Promise<void>; onSettings: () => void; onWorkflowEdit: (run: WorkflowRunWire, view: RunViewWire) => void
  onNavigate: (location: AppLocation, returnTo?: AppLocation) => void
  onPauseTurn?: (workspaceId: string, sessionId: string, request: GuiPauseRequest) => Promise<unknown>
}) {
  const [safeStorage] = useState<Storage>(() => storage ?? createBrowserSafeStorage('session'))
  const [fallbackPendingOps] = useState(
    () =>
      pendingOperations ??
      new PendingOperationsStore({
        storage:
          safeStorage instanceof SafeStorage
            ? safeStorage
            : new SafeStorage('session', () => safeStorage),
      }),
  )
  const activePendingOps = pendingOperations ?? fallbackPendingOps
  const pendingOpsSnap = useSyncExternalStore(
    activePendingOps.subscribe,
    activePendingOps.getSnapshot,
    activePendingOps.getSnapshot,
  )
  const coreInstanceId = activeCoreInstanceId ?? 'unknown'
  const [editHydrateBusy, setEditHydrateBusy] = useState(false)
  const forkedSessionCacheRef = useRef(new Map<string, SessionWire>())
  const [imageSupported,setImageSupported] = useState(false)
  const [permission, setPermission] = useState<ChatSettings['permission']>(null)
  const [hostAllowed, setHostAllowed] = useState(false)
  const [computerSelection, setComputerSelection] = useState<ComputerWindowSelection | null>(null)
  useEffect(() => {setHostAllowed(false); setComputerSelection(null)}, [permission, sessionId])
  const workspace = capabilities.workspace_id
  // Inspector scope 跟随当前 workspace + session；切换时保存原 scope、加载新
  // scope，回到原会话恢复标签顺序/当前标签/目标。
  useEffect(() => {
    inspector.setScope({workspaceId: workspace, sessionId})
    const handoff = planHandoff.current
    if (handoff?.workspaceId === workspace && handoff.sessionId === sessionId) {
      planHandoff.current = null
      inspector.openInspectorTab('workflow', handoff.draftId ? {workflowDraftId: handoff.draftId} : undefined)
    }
  }, [inspector, workspace, sessionId, planHandoff])
  const inspectorToggleRef = useRef<HTMLButtonElement>(null)
  const attachments=useAttachments(client,workspace,sessionId,capabilities.attachment_limits,safeStorage)
  const attachmentCompatible = attachmentsCompatible(attachments.entries, imageSupported)
  const chat = useMemo(() => new ChatStore(
    client, workspace, sessionId, undefined, () => void planStore.syncExternal(), scheduleReplyPaint,
  ), [client, workspace, sessionId, planStore])
  const onApprovalSettled = (result: import('../api/types').ApprovalResolveResultWire) => {
    setSettledApprovals(current => mergeApprovalViews(current, [result.approval]).slice(-20))
    void chat.refresh()
    void store.refreshPendingApprovals(true)
  }
  const state = useSyncExternalStore(chat.subscribe, chat.getState)
  const globalState = useSyncExternalStore(store.subscribe, store.getState)
  const approvalAccess = {
    checking: globalState.approvalsChecking,
    error: globalState.approvalsError,
    onRetryCheck: () => void store.refreshPendingApprovals(true),
    canDecide: (id: string) => {
      const current = store.getState()
      return !current.approvalsChecking && current.pendingApprovals.has(id)
    },
  }
  const [draft] = useState(() => new SessionDraft(drafts, workspace, sessionId))
  const workflowChoice = useSyncExternalStore(draft.subscribe, draft.getWorkflow)
  const draftError = useSyncExternalStore(draft.subscribe, draft.getError)
  const onText = draft.setText
  const setWorkflow = draft.setWorkflow
  const [error, setError] = useState<string | null>(null)
  const [outbox] = useState(() => new OutboxStorage(safeStorage))
  const [pending, setPending] = useState(false); const [failed, setFailed] = useState<InteractionInput | null>(() => outbox.read(workspace,sessionId))
  const [settledApprovals, setSettledApprovals] = useState<ApprovalWire[]>([])
  const [session, setSession] = useState<SessionWire | null>(null)
  const [lineage, setLineage] = useState<SessionLineageWire | null>(null)
  const [pendingEditRecordId, setPendingEditRecordId] = useState<string | null>(null)
  const lineageFetchedRef = useRef<{ client: ApiClient; workspace: string; sessionId: string } | null>(null)
  const lineageSeqRef = useRef(0)
  useEffect(() => {
    setLineage(null)
    setPendingEditRecordId(null)
    lineageFetchedRef.current = null
    lineageSeqRef.current += 1
  }, [client, workspace, sessionId])
  const [loadedTask, setTask] = useState<TaskRunWire | null>(null)
  const task = loadedTask?.task_run_id === session?.current_task_run_id ? loadedTask : null
  const [acceptanceSelection, setAcceptanceSelection] = useState<string | null>(null)
  const [outcomesPending, setOutcomesPending] = useState<ReadonlySet<string>>(new Set())
  const outcomeInFlight = useRef(new Set<string>())
  const [localCorrections, setLocalCorrections] = useState<Record<string, TaskAcceptanceCandidate>>({})
  const [changeCounts, setChangeCounts] = useState<Record<string, { count: number | null; hasMore: boolean }>>({})
  const probedChangeKeys = useRef(new Map<string, string>())
  useEffect(() => {
    setChangeCounts({})
    probedChangeKeys.current.clear()
  }, [workspace, sessionId])
  const currentTaskVersion = (candidate: TaskAcceptanceCandidate) => {
    const id = candidate.task.task_run_id
    const updated = globalState.tasks.get(id)
    return updated && updated.row_version > candidate.task.row_version ? {...candidate, task:updated} : candidate
  }
  const acceptanceCandidates = (state.snapshot?.acceptance_tasks ??
    (task?.status === 'ready_for_acceptance' ? [{task, summary:null, workflow_run_id:null}] : []))
    .map(currentTaskVersion).filter(candidate => candidate.task.status === 'ready_for_acceptance')
  const acceptanceByTask = new Map(acceptanceCandidates.map(candidate => [candidate.task.task_run_id, candidate]))
  const acceptance = selectedAcceptanceTask(acceptanceCandidates, acceptanceSelection)
  const outcomePending = !!acceptance && outcomesPending.has(acceptance.task.task_run_id)
  const [editingCorrection, setEditingCorrection] = useState<string | null>(null)
  const corrections = [...new Map([
    ...Object.values(localCorrections), ...(state.snapshot?.returned_workflow_tasks ?? []),
  ].map(candidate => [candidate.task.task_run_id, candidate])).values()]
    .map(currentTaskVersion).filter(candidate => candidate.task.status === 'open')
  const workflowEnabled = taskWorkflowAvailable(capabilities)
  const workflowChatRouting = capabilities.features.workflow_chat_routing?.available === true
  const [composerIntent, setComposerIntent] = useState<'steer' | 'follow_up'>('follow_up')
  const attachmentsAvailable = !!capabilities.features.attachments?.available
  const fileInput = useRef<HTMLInputElement>(null)
  const composerInput = useRef<HTMLTextAreaElement>(null)
  const [recoveryStatus, setRecoveryStatus] = useState<RecoveryStatus | null>(null)
  const recoveryProbe = useRef<string | null>(null)
  const [expandedContent, setExpandedContent] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  useEffect(() => {
    if (!notice || !['任务结果已接受。', '任务已退回修正。', '任务已放弃。', '任务已创建。', '正在取消…', '正在继续…', '正在停止…', '正在取消生成…', '正在暂停…'].includes(notice)) return
    const timer = window.setTimeout(() => setNotice(null), 5000)
    return () => window.clearTimeout(timer)
  }, [notice])
  const [connectingVisible, setConnectingVisible] = useState(false)
  useEffect(() => {
    if (state.connection !== 'connecting') {
      setConnectingVisible(false)
      return
    }
    const timer = window.setTimeout(() => setConnectingVisible(true), 350)
    return () => window.clearTimeout(timer)
  }, [state.connection])
  const showConnection = state.connection !== 'live' &&
    (state.connection !== 'connecting' || state.error !== null || connectingVisible)
  const {operations, operationCursor, loadingOperations, workflowCards,
    cardsCursor, loadingCards, cardsError, browsingCardHistory} = state
  const [operationBusy, setOperationBusy] = useState(false)
  const latestOperationForRun = new Map(operations.flatMap(item =>
    item.run ? [[item.run.workflow_run_id, item.command_id]] : [],
  ))
  const olderOperations = async () => {
    try {
      await chat.olderOperations()
    } catch (cause) {
      if (alive.current) setError(formatApiError(cause, '无法加载工作流操作历史'))
    }
  }
  const alive = useRef(true); const scroll = useRef<HTMLDivElement>(null); const follow = useRef(true)
  const lastTranscriptHeight = useRef<number | null>(null)
  const anchor = useRef<{id: string; offset: number} | null>(null); const [newMessages, setNewMessages] = useState(false)
  const taskGeneration = useRef(0)
  const [permissionFocus, setPermissionFocus] = useState(0)
  const handledPermissionFocus = useRef(0)
  const selection = useComposerSelection({
    externalTextareaRef: composerInput,
    externalTranscriptRef: scroll,
    followBottomRef: follow,
  })
  const { isSheet } = selection
  useEffect(() => {
    const element = scroll.current
    if (!element || typeof ResizeObserver !== 'function') return
    const observer = new ResizeObserver(() => {
      if (follow.current && !chat.missingLatest && !isSheet) {
        element.scrollTop = element.scrollHeight
      }
      lastTranscriptHeight.current = element.clientHeight
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [chat, isSheet])
  const [compactOpen, setCompactOpen] = useState(false)
  const [compactInstructions, setCompactInstructions] = useState('')
  const planState = useSyncExternalStore(planStore.subscribe, planStore.getState)
  // 执行过程区（agent-transparency P2.5）：capability 未广告时退化为阶段兜底总览。
  const activityEnabled = capabilities.activity_stream?.schema === 1
  const activityStore = useMemo(() => activityEnabled
    ? new ActivityStore(client, workspace, sessionId) : null, [client, workspace, sessionId, activityEnabled])
  const activitySubscribe = activityStore?.subscribe ?? noopSubscribe
  const activityGetState = activityStore?.getState ?? (() => NO_ACTIVITY)
  const activityState = useSyncExternalStore(activitySubscribe, activityGetState)
  const sendFrozen = useSyncExternalStore(
    subscriptionCoordinator?.subscribeFreeze ?? noopSubscribe,
    () => subscriptionCoordinator?.isSendFrozen(workspace) ?? false,
  )
  useEffect(() => {
    if (!subscriptionCoordinator) return
    const unregisterChat = subscriptionCoordinator.registerChat(workspace, chat)
    const unregisterActivity = activityStore
      ? subscriptionCoordinator.registerActivity(workspace, activityStore)
      : () => {}
    return () => {
      unregisterChat()
      unregisterActivity()
    }
  }, [subscriptionCoordinator, workspace, chat, activityStore])
  // Scenario state lives here so the plan panel and the run-record panel stay
  // in sync: the frozen run topology leads while no change candidate is open,
  // and the WorkflowPanel below then skips its duplicate canvas.
  const currentRunId = planState.view?.run?.workflow_run_id ?? null
  const [runPreferred, setRunPreferred] = useState<boolean | null>(null)
  useEffect(() => { setRunPreferred(null) }, [currentRunId, planState.view?.binding?.planning_binding_id])
  const planShowRun = planState.view !== null && planState.view.run !== null
    && (runPreferred ?? planRunTopologyDefault(planState.view))
  useEffect(() => {
    void planStore.start()
    return () => planStore.stop()
  }, [planStore])
  const queue = state.snapshot?.queue; const active = queue?.active_agent_run_id ?? null
  // Chat settings load once here; the composer renders the permission entry
  // on the toolbar left and the model · effort entry on the toolbar right.
  const settings = useChatSettings({client, workspace, session: sessionId, active: !!active, snapshot: state.snapshot?.settings, onImages: setImageSupported, onPermission: setPermission})
  const computerModelKey = JSON.stringify(settings.model)
  useEffect(() => setComputerSelection(null), [computerModelKey, workspace])
  // Unified execution projection: one source for header, composer, controls
  // and input capability, covering chat, planning and Workflow runs alike.
  const execution = state.snapshot?.execution ?? null
  const permissionsState = useChatPermissions({
    client,
    workspace,
    session: sessionId,
    open: selection.activePanel === 'permission' || selection.activePanel === 'model',
    activeAgentRunId: execution?.agent_run_id,
  })
  useEffect(() => {
    if (permissionFocus > handledPermissionFocus.current) {
      handledPermissionFocus.current = permissionFocus
      selection.open('permission')
      void permissionsState.loadPermissions()
    }
  }, [permissionFocus, selection, permissionsState])
  const planningGeneration = planningGenerationOf(planState.view)
  const planningRecoveryId = planState.view?.generation_recovery_id ?? null
  const busy = executionBusy(execution)
  const wasBusy = useRef(false)
  useEffect(() => {
    // Closing a chat execution can retire its approval without a durable
    // decision event. Remove stale actions while rechecking the workspace.
    if (wasBusy.current && !busy) void store.refreshPendingApprovals(true)
    wasBusy.current = busy
  }, [busy, store, sessionId])
  useEffect(() => {
    const recheck = () => {
      if (store.getState().approvalsChecking) void store.refreshPendingApprovals(true)
    }
    window.addEventListener('focus', recheck)
    return () => window.removeEventListener('focus', recheck)
  }, [store])
  const executionItems = execution?.executions.length ? execution.executions : execution ? [execution] : []
  const controlItems = executionItems.filter(item => ['stop', 'pause', 'resume'].some(
    kind => item.allowed_actions.includes(kind),
  ))
  const controlledExecution = controlItems.length === 1 ? controlItems[0] ?? null : null
  const multipleExecutions = controlItems.length > 1
  const stopping = executionStopping(controlledExecution)
    || (controlItems.length === 0 && execution?.executions.some(item => item.state === 'stopping') === true)
  const stopTarget = executionStopTarget(controlledExecution)
  const acceptsInput = executionAcceptsInput(execution)
  const controls = executionControls(controlledExecution)
  useLayoutEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  useEffect(() => {
    let activation = 0
    const start = () => {
      const ticket = ++activation
      // StrictMode can dispose the effect before either store needs a request.
      queueMicrotask(() => {
        if (ticket !== activation) return
        const extended = activityStore ? client.chatActivitySnapshot(workspace, sessionId).then(view => {
          if (typeof view?.stream_epoch !== 'string' || !view.stream_epoch || !Number.isSafeInteger(view.sequence) || view.sequence < 0 ||
            !Array.isArray(view.timeline?.items) || !view.queue || (view.session && view.session.session_id !== sessionId) ||
            typeof view.activity_epoch !== 'string' || !view.activity_epoch || !Array.isArray(view.activities) ||
            !Number.isSafeInteger(view.activity_sequence) || view.activity_sequence < 0) return null
          return view
        }) : undefined
        if (extended) void activityStore?.start(extended)
        void chat.start(extended?.catch(error => {
          if (error instanceof ApiError && error.status === 401) throw error
          return null
        }))
      })
    }
    const hide = () => { activation++; chat.stop(); activityStore?.stop() }
    const show = (event: PageTransitionEvent) => { if (event.persisted) start() }
    start()
    window.addEventListener('pagehide', hide)
    window.addEventListener('pageshow', show)
    return () => {
      hide()
      window.removeEventListener('pagehide', hide)
      window.removeEventListener('pageshow', show)
    }
  }, [activityStore, chat, client, workspace, sessionId])
  const projectedSession = state.snapshot?.session
  const projectedTaskVersion = state.snapshot?.current_task_row_version
  const reportedMissingRef = useRef<string | null>(null)
  useEffect(() => {
    if (
      state.connection === 'offline' &&
      state.lastErrorStatus === 404 &&
      !state.snapshot &&
      reportedMissingRef.current !== `${workspace}:${sessionId}`
    ) {
      reportedMissingRef.current = `${workspace}:${sessionId}`
      onSessionMissing?.(workspace, sessionId)
    }
  }, [state.connection, state.lastErrorStatus, state.snapshot, workspace, sessionId, onSessionMissing])
  useEffect(() => {
    if (!state.snapshot || projectedSession) return
    let cancelled = false
    void client.chatSession(workspace, sessionId).then(
      ({session, lineage: nextLineage}) => {
        if (!cancelled) {
          setSession(session)
          onSessionUpserted(session)
          if (nextLineage !== undefined) {
            lineageFetchedRef.current = { client, workspace, sessionId }
            setLineage(nextLineage ?? null)
          }
        }
      },
      err => {
        if (
          !cancelled &&
          err instanceof ApiError &&
          err.status === 404 &&
          reportedMissingRef.current !== `${workspace}:${sessionId}`
        ) {
          reportedMissingRef.current = `${workspace}:${sessionId}`
          onSessionMissing?.(workspace, sessionId)
        }
      },
    )
    return () => {cancelled = true}
  }, [client, workspace, sessionId, state.historyGeneration, projectedSession ? true : false,
    projectedSession ? null : execution?.revision, onSessionMissing])
  useEffect(() => {
    if (projectedSession) {setSession(projectedSession); onSessionUpserted(projectedSession)}
  }, [projectedSession?.updated_at, projectedSession?.metadata?.revision, projectedSession?.lifecycle,
    projectedSession?.health, projectedSession?.current_task_run_id])
  const activeParentId = (projectedSession ?? session)?.parent_session_id ?? null
  useEffect(() => {
    if (!activeParentId) return
    const prev = lineageFetchedRef.current
    if (prev && prev.client === client && prev.workspace === workspace && prev.sessionId === sessionId) {
      return
    }
    const seq = ++lineageSeqRef.current
    let cancelled = false
    void client.chatSession(workspace, sessionId).then(
      envelope => {
        if (cancelled || !alive.current || lineageSeqRef.current !== seq) return
        lineageFetchedRef.current = { client, workspace, sessionId }
        if (envelope?.lineage !== undefined) {
          setLineage(envelope.lineage ?? null)
        }
      },
      () => {
        // Keep child session open with fallback origin hint if lineage lookup fails.
      },
    )
    return () => { cancelled = true }
  }, [client, workspace, sessionId, activeParentId])
  const projectedTaskId = (projectedSession ?? session)?.current_task_run_id ?? null
  useEffect(() => {
    const taskId = projectedTaskId
    if (taskId && task?.task_run_id === taskId && projectedTaskVersion != null &&
      task.row_version >= projectedTaskVersion) return
    void loadCurrentTask(taskId)
  }, [projectedTaskId, projectedTaskVersion,
    projectedTaskVersion === undefined ? execution?.revision : null, state.historyGeneration])
  const refreshSession = async () => {
    await chat.refresh()
    if (!chat.getState().snapshot?.session) {
      const value = await client.chatSession(workspace, sessionId)
      if (alive.current) {
        setSession(value.session)
        onSessionUpserted(value.session)
        if (value.lineage !== undefined) {
          lineageFetchedRef.current = { client, workspace, sessionId }
          setLineage(value.lineage ?? null)
        }
        void loadCurrentTask(value.session.current_task_run_id)
      }
    }
  }
  useEffect(()=>{const guard=(event:Event)=>{if(draft.getError()){event.preventDefault();setNotice('请先保存或清理本标签草稿，再切换工作区。')}};window.addEventListener('morrow:before-workspace-switch',guard);return()=>window.removeEventListener('morrow:before-workspace-switch',guard)},[draft])
  useEffect(() => {
    if (!registerGuard) return
    return registerGuard({
      isDirty: () => Boolean(draft.getError()),
      confirmLeave: async () => {
        if (!draft.getError()) return true
        setNotice('请先保存或清理本标签草稿，再离开当前对话。')
        return false
      },
    })
  }, [registerGuard, draft])
  const isFirstUserMessage = (recordId: string): boolean => {
    if (state.cursor !== null) return false
    const target = state.items.find(item => item.kind === 'user_message' && item.source.record_id === recordId)
    if (!target) return false
    return !state.items.some(
      item =>
        item.order_key[0] < target.order_key[0] &&
        (item.kind === 'user_message' ||
          item.kind === 'assistant_message' ||
          item.kind === 'result' ||
          item.kind === 'turn_status'),
    )
  }
  const pendingEditHydrateOps = pendingOpsSnap.businessOps.filter(
    op => op.opKind === 'edit_fork' && op.phase === 'forked_pending_hydrate' && op.workspaceId === workspace && (op.resultSessionId === sessionId || op.parentSessionId === sessionId),
  )
  const hasPendingEditHydrate = pendingEditHydrateOps.length > 0

  const openForkedChildSession = async (op: PendingBusinessOperation, cached?: SessionWire) => {
    const targetSid = op.resultSessionId
    if (!targetSid) return
    if (activePendingOps.pendingAttachmentClones(op).length === 0) activePendingOps.clearBusinessOp(op)
    let resolved = cached ?? forkedSessionCacheRef.current.get(targetSid)
    if (!resolved && typeof client.chatSession === 'function') {
      try { resolved = (await client.chatSession(workspace, targetSid)).session } catch { /* fallback */ }
    }
    if (resolved) onFork(resolved)
    else onSelectSession(targetSid)
  }

  const hydrateEditForkOp = async (op: PendingBusinessOperation, childSession?: SessionWire, autoOpen = false) => {
    const targetSid = op.resultSessionId ?? childSession?.session_id
    if (!targetSid || editHydrateBusy) return
    setEditHydrateBusy(true)
    setError(null)
    try {
      const attDrafts = new AttachmentDraftStorage(safeStorage)
      const copied = attDrafts.read(workspace, targetSid)
      for (const item of activePendingOps.pendingAttachmentClones(op)) {
        const row = await client.cloneAttachment(workspace, op.parentSessionId, targetSid, item.attachmentId, item.cloneCommandId)
        copied.push({ key: item.cloneCommandId, name: row.name, row })
        attDrafts.write(workspace, targetSid, copied)
        activePendingOps.markAttachmentCloneCompleted(op, item.attachmentId, row.attachment_id)
      }
      if (targetSid === sessionId) attachments.reload()
      activePendingOps.clearBusinessOp(op)
      if (autoOpen && targetSid !== sessionId) await openForkedChildSession(op, childSession)
    } catch (e) {
      setError(`已创建新对话，仍有未复制附件：${e instanceof Error ? e.message : '复制失败'}`)
    } finally {
      if (alive.current) setEditHydrateBusy(false)
    }
  }

  const editMessage = async (recordId: string, confirmed = false) => {
    if (draft.getError() || failed) { setError('请先处理草稿或未确认发送。'); return }
    if (!confirmed && isFirstUserMessage(recordId)) { setPendingEditRecordId(recordId); return }
    setPendingEditRecordId(null)
    let recordedOp: PendingBusinessOperation | null = null
    const finishChild = async (op: PendingBusinessOperation, childId: string, text: unknown, cached?: SessionWire) => {
      if (typeof text === 'string') {
        try { drafts.write(workspace, childId, text) } catch (draftErr) {
          setError(draftErr instanceof Error ? draftErr.message : '写入新对话草稿失败，仍可打开新对话。')
          return
        }
      }
      if (activePendingOps.pendingAttachmentClones(op).length) await hydrateEditForkOp(op, cached, true)
      else if (cached) { activePendingOps.clearBusinessOp(op); onFork(cached) }
      else await openForkedChildSession(op)
    }
    try {
      const original = await client.chatContent(workspace, sessionId, recordId)
      if (original.content.length > 4096) throw new Error('原消息超过 4096 字符，请复制内容到新对话。')
      if (Object.keys(drafts.entries()).length >= 20) throw new Error('请先清理一份草稿后再试。')
      const refs = state.items.find(item => item.source.record_id === recordId)?.attachments ?? []
      const planned: PendingAttachmentClone[] = refs.map(ref => ({
        attachmentId: ref.attachment_id,
        name: (ref as { name?: string }).name ?? ref.attachment_id,
        cloneCommandId: commandId('edit_attachment'),
        completed: false,
      }))
      const editForkCmdId = commandId('edit_fork')
      recordedOp = activePendingOps.recordBusinessOp(
        {
          coreInstanceId,
          workspaceId: workspace,
          parentSessionId: sessionId,
          opKind: 'edit_fork',
          targetBoundaryKey: `edit:${recordId}`,
          commandId: editForkCmdId,
          editRecordId: recordId,
          phase: 'submitted',
          ...(planned.length ? { attachments: planned } : {}),
        },
        { draftText: original.content },
      )
      const result = await client.sessionFork(workspace, sessionId, editForkCmdId, { edit_record_id: recordId })
      const childId = result.session.session_id
      forkedSessionCacheRef.current.set(childId, result.session)
      const afterForkOp = activePendingOps.updateBusinessOp(recordedOp, { resultSessionId: childId, phase: 'forked_pending_hydrate' }) ?? { ...recordedOp, resultSessionId: childId, phase: 'forked_pending_hydrate' as const }
      await finishChild(afterForkOp, childId, original.content, result.session)
    } catch (e) {
      if (recordedOp && !recordedOp.resultSessionId) {
        if (!isAmbiguousApiError(e)) activePendingOps.clearBusinessOp(recordedOp)
        else if (typeof client.commandReceipt === 'function') {
          try {
            const rec = await activePendingOps.reconcileBusinessReceipt(client, recordedOp, coreInstanceId)
            if (rec.status === 'confirmed' && rec.resultSessionId) {
              await finishChild(rec.op, rec.resultSessionId, activePendingOps.getTransientBusinessPayload(recordedOp)?.draftText)
              return
            }
          } catch { /* show error */ }
        }
      }
      setError((e as Error).message)
    }
  }
  // Listen during commit so a previous mount can settle before passive effects run.
  useLayoutEffect(() => {
    const cleared = (event: Event) => {
      if ((event as CustomEvent<string>).detail === drafts.key(workspace,sessionId)) draft.clear()
      else if (draft.getError()) draft.setText(draft.getText())
    }
    const settled = (event: Event) => {
      const {key, input, accepted, cleared, error} = (event as CustomEvent<{
        key: string; input: InteractionInput; accepted: boolean; cleared: boolean; error: string | null
      }>).detail
      if (key !== drafts.key(workspace, sessionId) || failed?.client_message_id !== input.client_message_id) return
      if (cleared) draft.syncClearedSend(input)
      if (accepted) {
        attachments.consume(input.attachments)
        setHostAllowed(false)
        setComputerSelection(null)
      }
      setFailed(null)
      setError(error)
      void chat.refresh()
    }
    window.addEventListener('morrow:draft-cleared',cleared)
    window.addEventListener('morrow:send-settled', settled)
    return () => {
      window.removeEventListener('morrow:draft-cleared',cleared)
      window.removeEventListener('morrow:send-settled', settled)
    }
  }, [draft, drafts, workspace, sessionId, failed, chat, attachments])
  useEffect(() => { const warn = (e: BeforeUnloadEvent) => {if (draft.getError() || failed || pending) {e.preventDefault(); e.returnValue = ''}}; window.addEventListener('beforeunload',warn); return () => window.removeEventListener('beforeunload',warn) }, [draft, failed, pending])
  const returnToBottom = () => {
    follow.current = true
    anchor.current = null
    setNewMessages(false)
    if (state.trimmed) chat.latest()
    else {
      chat.followLatest()
      if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
    }
  }
  const older = () => { const el=scroll.current; const node=el && [...el.querySelectorAll<HTMLElement>('[data-item-id]')].find(n=>n.getBoundingClientRect().bottom>el.getBoundingClientRect().top); if (el && node) anchor.current={id:node.dataset.itemId!,offset:node.getBoundingClientRect().top-el.getBoundingClientRect().top}; follow.current=false; void chat.older() }
  const loadCurrentTask = async (id: string | null) => {
    const generation = ++taskGeneration.current
    if (!id) {setTask(null); return}
    try {
      const value = await client.getTask(id)
      if (alive.current && generation === taskGeneration.current && value.session_id === sessionId) {
        setTask(old => old?.task_run_id === value.task_run_id && old.row_version > value.row_version ? old : value)
        setError(old => old === '任务详情读取失败' ? null : old)
      }
    } catch {
      if (alive.current && generation === taskGeneration.current) setError('任务详情读取失败')
    }
  }
  const currentTaskRunId = session?.current_task_run_id ?? undefined
  const selectResult = (id: string, kind: 'artifacts' | 'workflow' = 'artifacts') => {
    setAcceptanceSelection(id)
    openInspector(kind, {taskRunId:id})
  }
  const openInspector = (kind: InspectorKind, target?: InspectorTarget) => {
    if (isEvidenceTab(kind)) {
      inspector.openInspectorTab(kind, target)
      return
    }
    inspector.openInspectorTab(kind, {
      ...(currentTaskRunId ? { taskRunId: currentTaskRunId } : {}),
      ...target,
    })
  }
  // React may batch two clicks before the pending state disables the button.
  const submitting = useRef(false)
  const submit = async (input: InteractionInput, discard = false) => {
    if (submitting.current) return
    const original = outbox.read(workspace, sessionId)
    if (original && original.client_message_id !== input.client_message_id) return
    submitting.current = true
    setPending(true);setFailed(input);setError(null);setNotice(null)
    try {
      if (!original) draft.markSent(input)
      outbox.write(workspace,sessionId,input)
      const result = discard ? {receipt: await client.chatDiscard(workspace, sessionId, input.client_message_id), rejection: undefined}
        : await admitChat(client, workspace, sessionId, input, original !== null)
      if (outbox.read(workspace, sessionId)?.client_message_id !== input.client_message_id) return
      const accepted = chatReceiptAccepted(result.receipt, input)
      if (!accepted && !result.rejection && !(discard && result.receipt === null)) {
        throw new Error('unconfirmed receipt')
      }
      outbox.write(workspace,sessionId,null)
      if (discard && accepted) setNotice('原消息已接纳，未重复发送。')
      const cleared = accepted && draft.clearSent(input)
      if (!alive.current) {
        window.dispatchEvent(new CustomEvent('morrow:send-settled', {
          detail: {key: drafts.key(workspace, sessionId), input, accepted, cleared,
            error: accepted ? null : result.rejection ?? '未收到原消息的接纳回执，草稿已保留。'},
        }))
      }
      if (!alive.current) return
      setFailed(null)
      if (!accepted) {
        setError(result.rejection ?? '未收到原消息的接纳回执，草稿已保留。')
        if (discard) void chat.refresh()
        return
      }
      attachments.consume(input.attachments); setHostAllowed(false); setComputerSelection(null)
      follow.current=true; await chat.refresh()
    } catch(e) {if(alive.current)setError(e instanceof ApiError ? formatApiError(e, e.message) : '接纳状态未知；可按原编号核对并重试。')}
    finally {submitting.current = false; if(alive.current)setPending(false)}
  }
  useEffect(() => {
    const input = outbox.read(workspace,sessionId)
    if (!input) {
      setFailed(null)
      return
    }
    let cancelled = false
    const unconfirmed = () => {if(!cancelled && outbox.read(workspace, sessionId)?.client_message_id === input.client_message_id)setError('上次发送尚待核对。请使用原编号重试，输入未被重新发送。')}
    void client.chatReceipt(workspace,sessionId,input.client_message_id).then(receipt => {
      if (cancelled || outbox.read(workspace, sessionId)?.client_message_id !== input.client_message_id) return
      if (!chatReceiptAccepted(receipt, input)) { unconfirmed(); return }
      outbox.write(workspace,sessionId,null);attachments.consume(input.attachments);setFailed(null)
      draft.clearSent(input)
      void chat.refresh()
    }, unconfirmed)
    return () => {cancelled=true}
  }, [client,workspace,sessionId,chat,outbox])
  const planningSubmit = async (objective: string) => {
    if (computerSelection) { setError('请先清除窗口选择再提交 Workflow。'); return }
    if (!objective.trim()) { setError('请先描述任务目标，再生成工作流计划。'); return }
    const submittedText = draft.getText()
    if (!planStore.getState().view) {
      await planStore.syncExternal()
      if (!alive.current || draft.getText() !== submittedText) return
      if (!planStore.getState().view) { setError('无法核对当前计划，请稍后重试。'); return }
    }
    if (planStore.hasUnsavedEdits) {
      setError('有未保存的节点编辑。请先保存或放弃编辑。')
      return
    }
    if (planStore.generating) { setError('已有生成正在进行，可在右侧面板取消后重试。'); return }
    openInspector('workflow')
    const references = attachments.references
    await planStore.submit(objective, references)
    if (alive.current && planStore.getState().error === null) {
      attachments.consume(references)
      if (draft.getText() === submittedText) onText('')
      follow.current = true
    }
  }

  const ordinarySend = (value: string, intent: InteractionInput['intent'] = 'send') => {
    if (hasPendingEditHydrate) { setError('待复制附件尚未完成，完成前暂不可自动发送'); return }
    if (failed) { setError('先核对上一条待发送消息，避免重复提交。'); return }
    const workflow = draft.getWorkflow()?.reference
    void submit({
      client_message_id: commandId('chat'), text: value, intent,
      ...(workflowChatRouting && intent === 'send' && workflow ? {workflow_reference: workflow} : {}),
      ...(attachments.references.length ? {attachments: attachments.references} : {}),
      ...(hostAllowed && permission === 'full-access-manual' ? {allow_unconfined_host:true} : {}),
      ...(computerSelection ? {computer_selection_id: computerSelection.selection_id} : {}),
      ...(intent !== 'send' && active ? {target_agent_run_id: active} : {}),
    })
  }

  const send = (intent: InteractionInput['intent']) => {
    if (hasPendingEditHydrate) { setError('待复制附件尚未完成，完成前暂不可自动发送'); return }
    if (computerSelection) {
      if (Date.parse(computerSelection.expires_at) <= Date.now()) {
        setError('窗口选择已过期，请重新读取或清除选择。'); return
      }
      if (permission !== 'full-access-manual' || (intent !== 'send' && intent !== 'follow_up')) {
        setError('窗口选择仅用于新普通对话运行，请先清除选择。'); return
      }
    }
    ordinarySend(draft.getText(), intent)
  }
  const action = async (fn: () => Promise<unknown>) => {
    setError(null)
    try {
      await fn()
      if (alive.current) await chat.refresh()
    } catch (error) {
      if (!alive.current) return
      if (error instanceof ApiError && error.status === 409) await chat.refresh()
      setError(formatApiError(error, '操作失败，请刷新后重试'))
    }
  }
  const withOutcomeLock = async (id: string, fn: () => Promise<void>) => {
    if (outcomeInFlight.current.has(id)) return
    outcomeInFlight.current.add(id)
    setOutcomesPending(new Set(outcomeInFlight.current))
    try { await fn() } finally {
      outcomeInFlight.current.delete(id)
      if (alive.current) setOutcomesPending(new Set(outcomeInFlight.current))
    }
  }
  const decideCandidate = async (candidate: TaskAcceptanceCandidate, kind: TaskOutcomeAction['kind']) => {
    const target = candidate.task
    if (target.status !== 'ready_for_acceptance') return
    await withOutcomeLock(target.task_run_id, async () => {
      setAcceptanceSelection(target.task_run_id)
      setError(null)
      try {
        const updated = await applyTaskOutcomeAction(client, target, kind)
        if (!alive.current) return
        store.rememberTask(updated)
        if (updated.task_run_id === currentTaskRunId) setTask(updated)
        if (kind === 'resume' && candidate.workflow_run_id && target.session_id !== sessionId) {
          setLocalCorrections(rows => ({...rows, [updated.task_run_id]: {...candidate, task:updated}}))
        }
        setNotice(kind === 'accept' ? '任务结果已接受。' : '任务已退回修正。')
        await chat.refresh()
      } catch (error) {
        if (!alive.current) return
        if (error instanceof ApiError && error.status === 409) {
          const fresh = await client.getTask(target.task_run_id).catch(() => null)
          if (fresh && alive.current) store.rememberTask(fresh)
          await chat.refresh()
        }
        if (alive.current) setError(formatApiError(error, '操作失败，请刷新后重试'))
      }
    })
  }
  const outcomeAction = async (kind: TaskOutcomeAction['kind']) => {
    if (!acceptance) {
      setNotice(acceptanceCandidates.length ? '请选择要处理的待验收任务。' : '当前没有待验收的任务结果。')
      return
    }
    await decideCandidate(acceptance, kind)
  }
  const closeCorrection = async ({task: target}: TaskAcceptanceCandidate) => {
    const id = target.task_run_id
    if (target.status !== 'open') return
    await withOutcomeLock(id, () => action(async () => {
      try {
        const updated = await client.cancelTask(id, target.row_version, commandId('cancel'))
          ?? await client.getTask(id)
        if (alive.current) store.rememberTask(updated)
      } catch (error) {
        if (error instanceof ApiError && error.status === 409) {
          const fresh = await client.getTask(id).catch(() => null)
          if (fresh && alive.current) store.rememberTask(fresh)
        }
        throw error
      }
    }))
  }
  const taskAction = async (operation: Extract<ChatOperation, { kind: 'cancel-task' | 'abandon-task' | 'resume-task' }>) => {
    if (!task) {
      setNotice('当前对话没有可操作的任务。')
      return
    }
    await action(async () => {
      if (operation.kind === 'cancel-task') {
        await client.cancelTask(task.task_run_id, task.row_version, commandId('cancel'))
        setNotice('正在取消…')
      } else if (operation.kind === 'abandon-task') {
        const summary = acceptanceByTask.get(task.task_run_id)?.summary?.slice(0, 100)
        if (!window.confirm([`确认放弃当前任务 ${task.task_run_id}？`, summary, '放弃后无法继续此任务。'].filter(Boolean).join('\n'))) return
        await client.operationCommand(`task-actions/${encodeURIComponent(task.task_run_id)}`, {
          action: 'abandon', confirmed: true, expected_row_version: task.row_version, command_id: commandId('abandon'),
        })
        setNotice('任务已放弃。')
      } else {
        await client.resumeTask(task.task_run_id, task.row_version, commandId('resume'))
        setNotice('正在继续…')
      }
      await loadCurrentTask(task.task_run_id)
    })
  }
  const handleChatOperation = async (operation: ChatOperation) => {
    if (operation.kind === 'artifacts' || operation.kind === 'workflow' || operation.kind === 'context') {
      openInspector(operation.inspector)
      return
    }
    if (operation.kind === 'compact') {
      setCompactOpen(true)
      return
    }
    if (operation.kind === 'accept-task') {
      await outcomeAction('accept')
      return
    }
    if (operation.kind === 'new-task') {
      await action(async () => {
        await client.operationCommand('tasks', { session_id: sessionId, command_id: commandId('task') })
        await refreshSession()
        setNotice('任务已创建。')
      })
      return
    }
    await taskAction(operation)
  }
  const submitCompact = () => void action(async () => {
    const result = await client.chatCommand(workspace, sessionId, 'compact', commandId('compact'), compactInstructions.trim())
    setNotice(result.message)
    setCompactInstructions('')
    setCompactOpen(false)
  })
  const loadRecoveryStatus = async (force = false) => {
    const health = session?.health ?? state.snapshot?.session?.health ?? ''
    const key = JSON.stringify({
      connection: state.connection,
      health,
      execution: execution?.revision ?? 0,
      executionState: execution?.state ?? 'idle',
      queue: queue?.revision ?? 0,
      planningGeneration: planningGeneration?.planning_operation_id ?? null,
      planningGenerationState: planningGeneration?.status ?? null,
      planningRecoveryId,
    })
    if (!force && recoveryProbe.current === key) return
    recoveryProbe.current = key
    try {
      const value = await client.chatRecoveryStatus(workspace, sessionId)
      if (alive.current) {
        setRecoveryStatus(value)
        if (force) setError(null)
      }
    } catch (e) {
      if (alive.current && force) {
        setError(formatApiError(e, '恢复状态读取失败，请刷新后重试'))
      }
    }
  }
  // A status read is automatic only after a durable recovery signal. It is
  // keyed by the current snapshot revision so reconnects and repeated frames
  // cannot create duplicate discovery or recovery commands.
  useEffect(() => {
    const health = session?.health ?? state.snapshot?.session?.health
    const recoveryFact = state.connection === 'live' && (
      execution?.state === 'needs_recovery' ||
      queue?.paused === true || health === 'needs_recovery' || health === 'quarantined' ||
      planningRecoveryId !== null
    )
    if (recoveryFact) void loadRecoveryStatus()
  }, [state.connection, state.snapshot?.session?.health, execution?.state, execution?.revision, queue?.paused, queue?.revision, session?.health, planningRecoveryId])
  const {control, runControl, stopExecution, pauseExecution, resumeExecution} = useChatExecutionControls({
    client, workspace, sessionId, queue, controlledExecution,
    action, refresh: () => chat.refresh(), setNotice, setError, onPauseTurn,
  })
  const inputLocked = pending || !!failed || sendFrozen || hasPendingEditHydrate
  const plusItems = workflowChatRouting && (
    <WorkflowPlusMenuItem disabled={inputLocked} onClick={() => selection.open('workflow', { workflowTrigger: 'plus' })} />
  )
  // On-demand chips: the chosen workflow mode stays visible inside the
  // composer; closing one restores the ordinary conversation.
  const tags = <>
    {computerSelection && <span className="composer-chip-wrap">
      <button type="button" className="composer-chip" onClick={() => setPermissionFocus(value => value + 1)}>
        桌面：{computerSelection.windows.map(item => item.display_label ?? item.app.bundle_id).join('、')}
      </button>
      <button type="button" className="composer-chip-close" aria-label="清除窗口选择" disabled={pending || !!failed}
        onClick={() => setComputerSelection(null)}>×</button>
    </span>}
    {workflowChatRouting && (
      <WorkflowReferenceTag
        value={workflowChoice}
        open={selection.activePanel === 'workflow'}
        disabled={inputLocked}
        regionId={selection.regionId}
        chipRef={selection.workflowChipRef}
        onToggle={() => selection.toggle('workflow')}
        onClear={() => setWorkflow(null)}
      />
    )}
  </>
  const commands = composerCommands({
    draft: false, planning: workflowEnabled, routing: workflowChatRouting,
    locked: inputLocked, hasTask: !!task,
    acceptanceReason: outcomePending ? '正在处理验收' : acceptance ? undefined
      : acceptanceCandidates.length ? '请先选择待验收的任务' : '暂无可验收的任务',
  })
  const clearSlash = () => { if (draft.getText().startsWith('/')) onText('') }
  const command = (name: string, fullText?: string) => {
    const given = (fullText ?? name).trim()
    if (name === '/use-workflow') {
      clearSlash()
      selection.open('workflow', { workflowTrigger: 'plus' })
      return
    }
    const operation = chatOperation(name)
    if (operation) {
      void handleChatOperation(operation)
      clearSlash()
      return
    }
    if (name === '/recovery' || name === '/recovery show') {
      void loadRecoveryStatus(true)
      clearSlash()
      return
    }
    if(name==='/grant'){setPermissionFocus(value => value + 1);clearSlash();return}
    if(name==='/exit'){setNotice('可关闭当前浏览器标签离开；已有运行继续由 Core 管理。草稿保留到标签关闭，未发送内容可先复制。');onText('');return}
    if (applyAssetCommand(given, {
      navigate: onNavigate,
      openLearningReview: () => openInspector('learning'),
      notify: setNotice,
    })) { clearSlash(); return }
    if (name === '/workflow' || name === '/plan') {
      // The command only counts when it is the first token of the message;
      // quoted text, code blocks and paths never reach this branch.
      const target = workflowTarget(given)
      if (target) { void planningSubmit(target) }
      else { openInspector('workflow'); clearSlash() }
      return
    }
    if (name==='/new') {void onNew();return}
    if (name==='/status') {openInspector('context');clearSlash();return}
    if (name === '/accept') {
      void outcomeAction('accept')
      clearSlash()
      return
    }
    const submittedText = draft.getText()
    void action(async()=>{
      const result=await client.chatCommand(workspace,sessionId,name.slice(1),commandId('command'));setNotice(result.message)
      if(alive.current&&submittedText.startsWith('/')&&draft.getText()===submittedText)onText('')
    })
  }
  const inspectRecovery = () => void loadRecoveryStatus(true)
  const recoveryChanged = async () => {
    await chat.refresh()
    await loadRecoveryStatus(true)
  }
  const reviewRecovery = () => {
    if (recoveryStatus?.owner === 'workflow' && recoveryStatus.opaque_target) {
      openInspector('workflow', {workflowRunId: recoveryStatus.opaque_target})
    } else {
      setNotice(null)
    }
  }
  const ownership = planState.view?.ownership ?? null
  const ownedRunId = ownership?.session_id === sessionId && ownership.role === 'node'
    ? ownership.workflow_run_id : null
  const ownTaskId = task?.session_id === sessionId ? task.task_run_id : null
  const runs = [...globalState.workflowRuns.values()].filter(({run}) => ownedRunId
    ? run.workflow_run_id === ownedRunId
    : run.origin_session_id === sessionId || run.root_session_id === sessionId
      || (run.root_session_id === undefined && !!ownTaskId && run.root_task_run_id === ownTaskId))
  const approvals = useMemo(() => mergeApprovalViews(
    uniqueApprovals([...globalState.pendingApprovals.values()]), uniqueApprovals(settledApprovals),
  ).filter(approval => {
    if (approval.session_id === sessionId) return true
    if (approval.origin_session_id !== undefined) return approval.origin_session_id === sessionId
    const run = approval.workflow_run_id ? globalState.workflowRuns.get(approval.workflow_run_id)?.run : null
    return !!run && ((run.origin_session_id ?? run.root_session_id) === sessionId
      || (run.root_session_id === undefined && !!ownTaskId && run.root_task_run_id === ownTaskId))
  }), [globalState.pendingApprovals, globalState.workflowRuns, ownTaskId, sessionId, settledApprovals])
  // 执行过程区归属（P10.1）：整个轨迹来自一个统一混合渲染列表——消息、执行
  // 区域、任务卡、控制回执、草稿与审批按确定性规则合并排序；计划与结果锚定
  // 在其任务的用户消息之后，无归属运行按到达顺序排在尾部，不再有独立追加块。
  const stages = state.snapshot?.stages
  const stageFrames = useMemo(() => liveStageFrames(stages ?? [], globalState.workflowRuns), [stages, globalState.workflowRuns])
  const activityRuns = useMemo(() => groupByRun(activityState.items), [activityState.items])
  // 阶段兜底/等待区域没有自己的活动 socket：同步信号退回 Chat 连接本身。
  const activityAvailable = activityEnabled && activityState.status !== 'offline'
  const regionStatus = activityAvailable ? activityState.status : state.connection === 'live' ? 'live' as const : 'reconnecting' as const
  const ownerStatusOf = (run: ActivityRun): string | null => {
    if (!run.key.startsWith('wf:')) return chatRunOwnerStatus(run, state.items)
    const id = run.key.slice(3)
    const current = execution?.executions.find(item => item.workflow_run_id === id)
    return current?.state ?? globalState.workflowRuns.get(id)?.run.status ?? null
  }
  const nodeExecutionOf = (runId: string, nodeId: string) =>
    (planState.view?.run?.workflow_run_id === runId
      ? planState.view.run.nodes.find(node => node.node_id === nodeId)?.execution
      : globalState.workflowRuns.get(runId)?.view?.nodes.find(item => item.node.node_id === nodeId)?.execution) ?? null
  // P10.3: pausing / paused / needs-recovery execution freezes region clocks —
  // elapsed excludes the frozen span instead of running a ghost timer.
  const timingFrozen = executionTimingFrozen(execution)
  const awaitingTurns = new Set<string>()
  const awaitingWorkflows = new Set(acceptanceCandidates.map(candidate => candidate.workflow_run_id))
  if (acceptanceByTask.size) {
    for (const item of state.items) {
      const {turn_id, task_run_id} = item.source
      if (turn_id && ((task_run_id && acceptanceByTask.has(task_run_id)) ||
          (item.result && acceptanceByTask.has(item.result.task_run_id)))) awaitingTurns.add(turn_id)
    }
  }
  const regionAwaitingAcceptance = (run: ActivityRun): boolean => {
    if (run.key.startsWith('turn:')) return awaitingTurns.has(run.key.slice(5))
    if (!run.key.startsWith('wf:')) return false
    const wfId = run.key.slice(3)
    const rootTask = globalState.workflowRuns.get(wfId)?.run.root_task_run_id
    return awaitingWorkflows.has(wfId) || (!!rootTask && acceptanceByTask.has(rootTask))
  }
  const renderRegion = (run: ActivityRun, stages: StageFrame[], key: string, regionApprovals: ApprovalWire[] = []) => <ActivityTimeline
    key={key} client={client} run={run} content={activityState.content} status={regionStatus}
    connection={state.connection}
    stages={run.key.startsWith('wf:') ? stageFrames.filter(s => s.workflow_run_id === run.key.slice(3)) : stages}
    busy={busy}
    frozen={timingFrozen}
    ownerStatus={ownerStatusOf(run)}
    awaitingAcceptance={regionAwaitingAcceptance(run)}
    nodeExecution={nodeId => run.key.startsWith('wf:') ? nodeExecutionOf(run.key.slice(3), nodeId) : null}
    approvals={regionApprovals}
    workspace={workspace}
    onApprovalSettled={onApprovalSettled}
    approvalAccess={approvalAccess}
    onSteer={async (identity, text) => (await client.chatNodeSteer(workspace, sessionId, {
      command_id: commandId('node-steer'), workflow_run_id: identity.workflow_run_id!,
      node_run_id: identity.node_run_id!, text,
    })).disposition}/>
  const replyDraft = state.snapshot?.draft ?? null
  const latest = {
    item: state.snapshot?.timeline.items.at(-1)?.item_id ?? state.items.at(-1)?.item_id,
    reply: replyDraft?.text,
    operation: operations.at(-1)?.command_id,
    queued: queue?.items.at(-1)?.client_message_id,
    queueCount: queue?.items.length ?? 0,
    approval: approvals.at(-1)?.approval_id,
    approvalCount: approvals.length,
    activity: activityState.items.at(-1)?.activity_id,
    activityCount: activityState.items.length,
    cardPosition: workflowCards[0]?.position ?? -1,
  }
  const previousLatest = useRef(latest)
  useLayoutEffect(() => {
    const previous = previousLatest.current
    previousLatest.current = latest
    const element = scroll.current
    if (!element) return
    if (anchor.current) {
      const {id, offset} = anchor.current
      const node = [...element.querySelectorAll<HTMLElement>('[data-item-id]')].find(row => row.dataset.itemId === id)
      if (node) element.scrollTop += node.getBoundingClientRect().top - element.getBoundingClientRect().top - offset
      anchor.current = null
    } else if (follow.current && !chat.missingLatest) {
      element.scrollTop = element.scrollHeight
    } else if (
      latest.item && latest.item !== previous.item ||
      latest.reply && latest.reply !== previous.reply ||
      latest.queueCount >= previous.queueCount && latest.queued && latest.queued !== previous.queued ||
      latest.operation && latest.operation !== previous.operation ||
      latest.approvalCount > previous.approvalCount ||
      latest.approvalCount === previous.approvalCount && latest.approval !== previous.approval ||
      latest.activityCount > previous.activityCount ||
      latest.activityCount === previous.activityCount && latest.activity !== previous.activity ||
      latest.cardPosition > previous.cardPosition
    ) {
      setNewMessages(true)
    }
  }, [state.items, latest.item, replyDraft?.text, queue?.items.length, latest.queued, operations,
    approvals.length, latest.approval, activityState.content, activityState.items.length, latest.activity,
    workflowCards.length, latest.cardPosition])

  const transcript = useMemo(() => buildTranscript({
    items: state.items.filter(item =>
      item.kind !== 'plan_version' &&
      !(item.source.source_kind === 'chat_interaction' && !item.source.record_id &&
        (item.kind === 'user_message' || item.kind === 'control_input')) &&
      (item.kind !== 'planning_input' || item.planning !== undefined || typeof item.content === 'string') &&
      (item.kind !== 'turn_status' || typeof item.content !== 'object' || item.content?.finish_reason !== 'stop'),
    ),
    runs: activityRuns,
    stageFrames,
    busy,
    cards: workflowCards,
    operations,
    draft: replyDraft,
    approvals,
    placeApprovalsInActivity: activityAvailable,
    rootTaskOf: wfId => globalState.workflowRuns.get(wfId)?.run.root_task_run_id ?? null,
  }), [state.items, activityRuns, stageFrames, busy, workflowCards, operations, replyDraft,
    approvals, activityAvailable, globalState.workflowRuns])
  // 结果条目与其 Workflow 卡片按明确来源 ID 去重：同一运行已有可读结果
  // 条目时，卡片不再重复终态正文，也不隐藏其他节点的独立回答。
  const resultRuns = new Set(
    state.items.flatMap(item => item.kind === 'result' && item.result?.workflow_run_id ? [item.result.workflow_run_id] : []),
  )
  const latestResultByTask = new Map(state.items.flatMap(item =>
    item.kind === 'result' && item.result ? [[item.result.task_run_id, item.item_id] as const] : [],
  ))
  // Historical results already carry their file references. Only supplement live
  // acceptance candidates, so opening a long chat never probes every past task.
  useEffect(() => {
    if (state.connection === 'offline') return
    for (const { task } of acceptanceCandidates) {
      const { task_run_id: id, row_version: version } = task
      const probeKey = `${version}:${state.historyGeneration}`
      if (probedChangeKeys.current.get(id) === probeKey) continue
      probedChangeKeys.current.set(id, probeKey)
      if (!client.workspaceChanges) {
        setChangeCounts(prev => ({ ...prev, [id]: { count: null, hasMore: false } }))
        continue
      }
      void client.workspaceChanges(workspace, sessionId, { task_run_id: id }).then(
        page => {
          if (!alive.current || probedChangeKeys.current.get(id) !== probeKey) return
          if (!Array.isArray(page?.items)) {
            setChangeCounts(prev => ({ ...prev, [id]: { count: null, hasMore: false } }))
            return
          }
          const fileCount = new Set(page.items.map(item => item.path || item.change_id)).size
          setChangeCounts(prev => ({
            ...prev,
            [id]: { count: fileCount, hasMore: page.next_cursor != null },
          }))
        },
        () => {
          if (!alive.current || probedChangeKeys.current.get(id) !== probeKey) return
          setChangeCounts(prev => ({ ...prev, [id]: { count: null, hasMore: false } }))
        },
      )
    }
  }, [acceptanceCandidates, client, sessionId, state.connection, state.historyGeneration, workspace])
  const appendToDraft = (question: string) => {
    const text = draft.getText()
    onText(text ? `${text}\n\n${question}` : question)
    composerInput.current?.focus()
  }
  const followUpResult = (result: import('../api/types').TaskResultWire) => {
    const summaryText = result.summary ? outcomeSummary(result.summary, result.task_status).slice(0, 80) : ''
    appendToDraft(`请基于此结果继续：${summaryText && summaryText !== '待验收' ? `\n${summaryText}\n` : '\n'}`)
  }
  const inlineAcceptanceTaskIds = new Set(
    transcript.entries.flatMap(entry => {
      if (entry.kind === 'item') {
        const item = entry.item
        const taskId = item.result?.task_run_id
        if (item.kind !== 'result' || !item.result || !taskId || item.result.task_status !== 'ready_for_acceptance') {
          return []
        }
        const latestTask = globalState.tasks.get(taskId)
        const prior = latestResultByTask.get(taskId) !== item.item_id ||
          (latestTask !== undefined && latestTask.status !== 'ready_for_acceptance')
        return !prior && acceptanceByTask.has(taskId) ? [taskId] : []
      }
      if (entry.kind === 'card') {
        const taskId = entry.card.task_run_id
        return taskId && acceptanceByTask.has(taskId) ? [taskId] : []
      }
      return []
    }),
  )
  /** 结果列表、助手 Markdown 与产物面板共用的文件打开入口。 */
  const openFile = useCallback((target: FileTarget) => { inspector.openFile(target) }, [inspector])
  const renderEntry = (entry: TranscriptEntry) => {
    switch (entry.kind) {
      case 'item': {
        const item = entry.item
        if (item.planning) {
          const {objective, status, draft_id: draftId, draft_version: version} = item.planning
          const currentDraft = planState.view?.draft?.draft
          const visibleDraft = draftId !== null && currentDraft?.draft_id === draftId &&
            currentDraft.row_version === version
          return <article className="chat-message rounded-lg border border-subtle p-3"
            data-kind="planning-card" data-item-id={item.item_id} aria-label="工作流计划">
            <div className="message-meta"><strong>工作流计划</strong>
              <span>{PLANNING_LABELS[status] ?? '状态待确认'}</span></div>
            <p className="whitespace-pre-wrap break-words">{objective}</p>
            {version !== null && <details className="text-xs text-secondary"><summary>技术诊断信息</summary>
              <p>草稿版本 · {version}</p>
            </details>}
            {visibleDraft && <button type="button" className="editor-button" onClick={() =>
              openInspector('workflow', {workflowDraftId: draftId})}>
              {planState.view?.control.start_available ? '查看并开始' : '查看计划'}
            </button>}
          </article>
        }
        const taskId = item.result?.task_run_id
        const latestTask = taskId ? globalState.tasks.get(taskId) : undefined
        const priorResult = item.kind === 'result' && !!taskId &&
          (latestResultByTask.get(taskId) !== item.item_id ||
            (latestTask !== undefined && latestTask.status !== 'ready_for_acceptance'))
        const inlineCandidate = taskId && !priorResult ? acceptanceByTask.get(taskId) : undefined
        const taskChange = taskId && !priorResult ? changeCounts[taskId] : undefined
        const editState = item.kind==='user_message'&&item.source.record_id ? editForkState(item) : null
        return <div className={`chat-entry ${item.kind === 'user_message' ? 'chat-entry-user' : ''}`}>
          <ChatMessage item={item} client={client} onOpenFile={openFile} onOpenSettings={onSettings}
            expanded={expandedContent===item.item_id} onExpand={()=>setExpandedContent(item.item_id)}
            onTask={selectResult} onChanges={(id, label)=>openInspector('changes',{taskRunId:id, ...(label ? {label} : {})})}
            onDecide={inlineCandidate ? kind => void decideCandidate(inlineCandidate, kind) : undefined}
            onFollowUp={item.kind === 'result' && !priorResult ? followUpResult : undefined}
            acceptancePending={!!inlineCandidate && outcomesPending.has(inlineCandidate.task.task_run_id)}
            changeCount={taskChange?.count} changeCountHasMore={taskChange?.hasMore}
            priorResult={priorResult}/>
          {editState&&<button className="message-edit-button" disabled={busy||!!queue?.items.length||!editState.enabled} title={editState.enabled?'从此消息之前的闭合对话分叉；首条消息创建空对话。在新对话中编辑并发送。':(editState.hint??'')} onClick={()=>void editMessage(item.source.record_id!)}>编辑到新对话</button>}
          {editState&&!editState.enabled&&<p className="message-edit-hint text-xs text-secondary">{editState.hint}</p>}
          {pendingEditRecordId===item.source.record_id&&(
            <div className="selection-binding-card space-y-1.5" role="region" aria-label="确认编辑首条消息">
              <div className="text-xs">从空白对话开始，原文将放入草稿</div>
              <div className="text-xs text-secondary">沿用当前项目文件，不会回退或修改工作区文件。</div>
              <div className="flex flex-wrap gap-2 pt-1">
                <button type="button" className="editor-button approval-primary-action" disabled={busy||!!queue?.items.length} onClick={()=>void editMessage(item.source.record_id!, true)}>确认从空白对话开始</button>
                <button type="button" className="editor-button" onClick={()=>setPendingEditRecordId(null)}>取消</button>
              </div>
            </div>
          )}
        </div>
      }
      case 'region':
        return renderRegion(entry.run, entry.stages, entry.id, entry.approvals)
      case 'card': {
        const card = entry.card
        const cardAcceptance = card.task_run_id ? acceptanceByTask.get(card.task_run_id) : undefined
        const cardChange = card.task_run_id ? changeCounts[card.task_run_id] : undefined
        const cardHasResultItem = !!card.task_run_id && latestResultByTask.has(card.task_run_id)
        const cardSummary = card.outcome && !(card.workflow_run_id !== null && resultRuns.has(card.workflow_run_id))
          ? outcomeSummary(card.outcome.summary, card.outcome.task_status)
          : ''
        const statusText = cardAcceptance && (!card.run_status || card.run_status === 'completed')
          ? '执行完成，等待验收'
          : card.run_status
            ? workflowStatusLabel(card.run_status)
            : INTERACTION_STATUS_LABELS[card.status] ?? '状态待确认'
        const cardHasKnownChanges = Boolean(cardChange && cardChange.count !== null && (cardChange.count > 0 || cardChange.hasMore))
        const cardHasChanges = cardHasKnownChanges || cardChange?.count === null
        return <article className="chat-message rounded-lg border border-subtle p-3" data-kind="workflow-card">
          <div className="message-meta">
            <span className="chat-result-status">工作流任务 · {statusText}</span>
          </div>
          <details className="text-xs text-secondary"><summary>技术诊断信息</summary>
            <p>{card.workflow.workflow_definition_id} · {card.workflow_run_id} · {card.task_run_id}</p>
          </details>
          <p className="whitespace-pre-wrap">{card.text}</p>
          {cardSummary && (!cardAcceptance || cardSummary !== '待验收') && <p>{cardSummary}</p>}
          {card.task_run_id && <div className="chat-result-actions">
            {cardHasChanges && cardChange && (
              <button type="button" className={cardHasKnownChanges ? "editor-button approval-primary-action" : "editor-button"} onClick={() => openInspector('changes', { taskRunId: card.task_run_id!, label: card.text.split('\n')[0].trim().slice(0, 28) })}>
                {cardHasKnownChanges ? `查看 ${cardChange.count}${cardChange.hasMore ? '+' : ''} 个文件的改动` : '查看代码变更'}
              </button>
            )}
            {cardAcceptance && !cardHasResultItem && <>
              <button type="button" className={cardHasKnownChanges ? "editor-button" : "editor-button approval-primary-action"}
                disabled={outcomesPending.has(card.task_run_id)}
                onClick={() => void decideCandidate(cardAcceptance, 'accept')}>
                {outcomesPending.has(card.task_run_id) ? '处理中…' : '接受结果'}
              </button>
              <button type="button" className="editor-button"
                disabled={outcomesPending.has(card.task_run_id)}
                onClick={() => void decideCandidate(cardAcceptance, 'resume')}>
                退回修正
              </button>
            </>}
            <button type="button" className="editor-button" onClick={()=>selectResult(card.task_run_id!,'workflow')}>查看计划与产物</button>
            <button type="button" className="editor-button" onClick={() =>
              appendToDraft(`请基于这份工作流结果继续：${card.outcome ? `\n${card.outcome.summary.slice(0, 80)}\n` : ''}`)
            }>追问此结果</button>
          </div>}
        </article>
      }
      case 'operation': {
        const item = entry.operation
        return <Suspense fallback={null}>
          <WorkflowOperationCard item={item} busy={operationBusy}
            latest={item.run != null && latestOperationForRun.get(item.run.workflow_run_id) === item.command_id}
            onDecide={choice => {
              setOperationBusy(true)
              void action(async () => {
                const result = await client.decideWorkflowOperation(workspace, sessionId, item, choice)
                chat.updateOperation(result.operation)
              }).finally(() => setOperationBusy(false))
            }}
            onControl={(run, choice) => void runControl(run, choice)}
            onOpenRun={runId => openInspector('workflow', {workflowRunId: runId})}
            onOpenDraft={draftId => openInspector('workflow', {workflowDraftId: draftId})}/>
        </Suspense>
      }
      case 'draft':
        return <article className="chat-message" data-kind="reply-draft"><p className="mb-2 text-xs text-secondary">Morrow · 正在回复</p><Markdown text={entry.text} onOpenFile={openFile}/></article>
      case 'approval': {
        const a = entry.approval
        return <InlineApprovalCard approval={a} client={client} workspace={workspace} onSettled={onApprovalSettled} approvalAccess={approvalAccess}/>
      }
    }
  }
  // P09.1: composer primary control from the shared derivation. Missing
  // transport (chat turn pause) or owner identity renders disabled with the
  // honest reason — the control never pretends to have acted.
  const composerPrimaryControl = (() => {
    const primary = controls.primary
    if (!primary) return undefined
    const {kind, label, settling} = primary
    const target = executionControlTarget(controlledExecution, kind)
    const disabledReason = target === null
      ? '暂时无法操作，请刷新后重试。'
      : kind === 'pause' && target.kind === 'chat' && !onPauseTurn ? '当前无法暂停。' : null
    const recovering = kind === 'resume' && target?.kind === 'workflow' &&
      planState.view?.run?.workflow_run_id === target.workflowRunId &&
      planState.view?.run?.nodes.some(node => node.execution?.reason === 'provider_failure')
    const description = recovering ? '从中断处恢复' : label
    return {kind, label: description, settling, disabledReason, onTrigger: () => kind === 'pause' ? pauseExecution() : resumeExecution()}
  })()
  // Chat resume and continue_queue use the same command. Leave workflow
  // resume separate because it addresses a specific workflow run.
  const recoveringChat = executionItems.some(item =>
    item.owner === 'chat' && item.state === 'needs_recovery')
  const resumesChat = composerPrimaryControl?.kind === 'resume' &&
    executionControlTarget(controlledExecution, 'resume')?.kind === 'chat'
  const composerReady = acceptsInput && (attachments.ready && attachmentCompatible && settings.ready) && state.connection === 'live' && session?.lifecycle === 'active' && session.health === 'ok' && !sendFrozen && !hasPendingEditHydrate
  const hasUsableModel = settings.catalog?.providers.some(p => isCredentialConfigured(p.credential_status) && p.models.length > 0) ?? false
  const activeBinding = resolveActiveTaskBinding({
    execution,
    permissions: permissionsState.permissions,
    planView: planState.view,
    recoveryStatus,
    queuePaused: queue?.paused,
  })
  const pendingApprovalsCount = approvals.filter(a => a.resolution === 'pending').length
  const permissionUnavailable = !!settings.value && !!settings.permission &&
    !settings.permissionPresets.some(p => p.preset === settings.permission && p.available)

  const activityDoneCount = activityState.items.filter(
    item => item.state === 'succeeded' || item.state === 'failed' || item.state === 'cancelled',
  ).length
  const evidenceVersion = [
    state.historyGeneration,
    state.items.length,
    state.items.at(-1)?.item_id ?? '',
    session?.current_task_run_id ?? '',
    task?.row_version ?? '',
    acceptanceCandidates.map(c => `${c.task.task_run_id}:${c.task.row_version}`).join(','),
    runs.map(r => `${r.run.workflow_run_id}:${r.run.row_version}`).join(','),
    activityState.items.length,
    activityDoneCount,
  ].join('|')

  return <section className="chat-session-workspace" aria-label="中心 Chat" data-session-id={sessionId}>
    <ChatColumns store={inspector} foreground={foreground} returnFocusRef={inspectorToggleRef} fallbackFocusRef={composerInput} centerRef={selection.workspaceRef as RefObject<HTMLDivElement | null>} bodyProps={{
      client,
      workspaceId: workspace,
      sessionId,
      currentTaskRunId,
      syncStore: store,
      planStore,
      connection: state.connection,
      evidenceVersion,
      activityStore,
      runs,
      composerRunIds: new Set(controlItems.flatMap(item =>
        item.owner === 'workflow' && item.workflow_run_id ? [item.workflow_run_id] : [],
      )),
      showRun: planShowRun,
      onPreferRun: setRunPreferred,
      onReturnToRoot: ownership?.origin_session_id || ownership?.root_session_id
        ? () => onSelectSession((ownership.origin_session_id ?? ownership.root_session_id)!)
        : null,
      onWorkflowEdit,
      focusNodeId: ownedRunId !== null ? ownership?.node_id ?? null : null,
      onNavigate: location => onNavigate(location, { kind: 'chat' }),
      onOpenFile: openFile,
      fileBuffers,
      registerGuard,
    }} center={() => <>
      <header ref={selection.headerRef} className="chat-session-header">
        <div className="chat-session-header-start">
          <ShellSidebarToggle />
          <div className="chat-session-title">
            <h2 title={session?.metadata?.title || '新对话'}>{session?.metadata?.title || '新对话'}</h2>
            {(workspaceName || ownership?.role === 'node' || executionLabel(execution) || queue?.paused) && (
              <p title={workspaceName ? `${workspaceName}` : undefined}>
                {[
                  workspaceName,
                  ownership?.role === 'node'
                    ? '工作流执行节点 · 执行详情'
                    : (execution?.owner === 'workflow' &&
                        execution.workflow_run_id &&
                        planState.view?.run?.workflow_run_id === execution.workflow_run_id
                        ? workflowPhaseLabel(
                            execution.state,
                            planState.view.run.nodes.some(node => node.execution?.reason === 'provider_failure'),
                          )
                        : null) ??
                      executionLabel(execution) ??
                      (queue?.paused ? '队列已暂停' : null),
                ]
                  .filter(Boolean)
                  .join(' · ')}
              </p>
            )}
          </div>
        </div>
        <div className="chat-header-actions">
          {session && (
            <Suspense fallback={null}>
              <LazySessionActions
                client={client}
                workspace={workspace}
                session={session}
                active={busy || !!queue?.items.length}
                pendingOperations={activePendingOps}
                activeCoreInstanceId={activeCoreInstanceId}
                onChanged={refreshSession}
                onFork={onFork}
                onNew={onNew}
                onInspectRecovery={inspectRecovery}
                onOpenWorkflow={() => openInspector('workflow')}
              />
            </Suspense>
          )}
          <InspectorHeaderButtons store={inspector} toggleRef={inspectorToggleRef}/>
        </div>
      </header>
      {(activeParentId || lineage) && (
        <div role="region" aria-label="分叉来源" className="flex flex-wrap items-center justify-between gap-2 border-b border-subtle bg-raised px-4 py-2 text-xs text-secondary">
          <span>
            {lineage
              ? `来自原对话「${lineage.parent_title || '原对话'}」${lineage.turn_number != null ? `第 ${lineage.turn_number} 轮` : ''}`
              : '来自历史分叉对话'}
          </span>
          {lineage && (
            lineage.parent_available
              ? <button type="button" className="editor-button" onClick={() => onSelectSession(lineage.parent_session_id)}>查看原对话</button>
              : <span>原对话不可用</span>
          )}
        </div>
      )}
      {session && (session.lifecycle!=='active'||session.health!=='ok') && <p role="status" className="p-3">对话{SESSION_STATES[session.lifecycle] ?? SESSION_STATES[session.health] ?? '暂不可用'}。请在“管理对话”中查看状态或恢复对话。</p>}

      {showConnection && <div role="status" className="p-2 text-sm">{state.error ?? '连接中…'} <button className="editor-button" onClick={()=>chat.retry()}>重新连接</button></div>}
      {approvalAccess.error && !approvals.length && <div role="alert">{approvalAccess.error}
        <button className="editor-button" onClick={approvalAccess.onRetryCheck}>重新核对审批状态</button>
      </div>}
      <ChatTranscript scroll={scroll} transcript={transcript} renderEntry={renderEntry} hidden={isSheet}
        onScroll={() => {
          const element = scroll.current
          if (!element) return
          if (lastTranscriptHeight.current !== null && element.clientHeight !== lastTranscriptHeight.current && follow.current && !chat.missingLatest) {
            lastTranscriptHeight.current = element.clientHeight
            element.scrollTop = element.scrollHeight
            return
          }
          lastTranscriptHeight.current = element.clientHeight
          follow.current = !chat.missingLatest && element.scrollHeight - element.scrollTop - element.clientHeight < 70
          if (follow.current) {
            chat.followLatest()
            setNewMessages(false)
          }
        }}
        history={{cursor: state.cursor, loading: state.loadingHistory, trimmed: state.trimmed, onOlder: older,
          onLatest: returnToBottom}}
        operations={{cursor: operationCursor, loading: loadingOperations, onOlder: olderOperations}}
        runs={{cursor: cardsCursor, loading: loadingCards, browsing: browsingCardHistory === true, error: cardsError,
          onOlder: () => chat.olderCards(), onLatest: () => chat.latestCards()}}/>
      {newMessages && !isSheet && <button className="chat-new-message editor-button" onClick={returnToBottom}>有新消息 · 返回底部</button>}

      <SessionSelectionHost
        draft={draft}
        selection={selection}
        commands={commands}
        canAttach={attachmentsAvailable}
        hasAttachments={attachments.entries.length > 0}
        pending={inputLocked}
        ready={composerReady}
        active={!!active}
        intent={active ? composerIntent : 'send'}
        plusItems={plusItems}
        onPickFiles={() => fileInput.current?.click()}
        onCommand={command}
        onSend={send}
        permissionPanel={{
          title: '权限 · 当前会话',
          subtitle: settings.active ? '当前会话有运行中任务；新设置用于后续消息' : '应用于当前会话',
          content: (
            <ChatPermissionBody
              settings={settings}
              client={client}
              workspace={workspace}
              session={sessionId}
              permissionsState={permissionsState}
              hostAllowed={hostAllowed}
              onHostAllowedChange={allowed => {
                setHostAllowed(allowed)
                if (allowed) setComputerSelection(null)
              }}
              computerSelection={computerSelection}
              computerDisabled={pending || !!failed}
              onComputerSelectionChange={value => {
                setComputerSelection(value)
                if (value) setHostAllowed(false)
              }}
              pendingApprovalsCount={pendingApprovalsCount}
              onScrollToApprovals={() => {
                selection.close({ restoreFocus: false })
                scroll.current?.querySelector('.inline-approval-card')?.scrollIntoView?.({ block: 'nearest' })
              }}
              focusAuthSignal={permissionFocus}
              onCloseAfterSelect={() => selection.close({ restoreFocus: 'trigger' })}
            />
          ),
        }}
        modelPanel={{
          title: '模型与思考程度',
          subtitle: '当前会话',
          content: (
            <ChatModelBody
              settings={settings}
              activeBinding={activeBinding}
              onOpenSettings={onSettings}
              onCloseAfterSelect={() => selection.close({ restoreFocus: 'trigger' })}
            />
          ),
        }}
        workflowPanel={workflowChatRouting && (
          <WorkflowPickerPanel
            client={client}
            value={workflowChoice}
            disabled={inputLocked}
            selection={selection}
            onChange={value => setWorkflow(value)}
          />
        )}
      />

      <div ref={selection.bottomRef} className="chat-bottom" hidden={isSheet} inert={isSheet}><div className="chat-reading">
        <div className="chat-input-options">
        {(acceptanceCandidates.length > 1 || (acceptanceCandidates.length === 1 && !inlineAcceptanceTaskIds.has(acceptanceCandidates[0].task.task_run_id))) && (
          <ChatAcceptanceBar candidates={acceptanceCandidates} selected={acceptance ?? null} pending={outcomePending}
            changeCount={acceptance ? changeCounts[acceptance.task.task_run_id]?.count : undefined}
            changeCountHasMore={acceptance ? changeCounts[acceptance.task.task_run_id]?.hasMore : false}
            onChanges={(id, label) => openInspector('changes', { taskRunId: id, ...(label ? { label } : {}) })}
            onSelect={setAcceptanceSelection} onDecide={outcomeAction}/>
        )}
        {corrections.map(correction => <div key={correction.task.task_run_id} className="flex flex-wrap gap-2 p-2">
          <span>已退回 · {correction.summary?.slice(0, 80) || '工作流结果'} · 任务 {correction.task.task_run_id.slice(-8)}</span>
          <button type="button" className="editor-button" onClick={() => setEditingCorrection(correction.task.task_run_id)}>编写修正说明</button>
          {editingCorrection === correction.task.task_run_id && <form key={correction.task.row_version} onSubmit={event => {
            event.preventDefault()
            const form = event.currentTarget
            const instructions = String(new FormData(form).get('instructions')).trim()
            const id = correction.task.task_run_id
            const run = correction.workflow_run_id
            if (!instructions || !run) return
            const key = form.dataset.command ??= commandId('correction')
            void withOutcomeLock(id, () => action(async () => {
              await client.rerunRun(run, true, key, {origin_session_id:sessionId, task_run_id:id, expected_row_version:correction.task.row_version, instructions})
              if (!alive.current) return
              setLocalCorrections(rows => {
                const next = {...rows}
                delete next[id]
                return next
              })
              setEditingCorrection(null)
              setNotice('已提交原任务的修正重跑。')
            }))
          }}>
            <p>运行 {correction.workflow_run_id} · 将使用新预算完整重跑，可能再次写入文件。</p>
            <textarea className="w-full" name="instructions" aria-label="修正要求" maxLength={2000} required disabled={outcomesPending.has(correction.task.task_run_id)} onChange={event=>{delete event.currentTarget.form!.dataset.command}}/>
            <button className="editor-button" disabled={outcomesPending.has(correction.task.task_run_id)}>确认修正并完整重跑</button>
          </form>}
          <button type="button" className="editor-button" disabled={outcomesPending.has(correction.task.task_run_id)}
            onClick={()=>void closeCorrection(correction)}>取消原任务</button>
        </div>)}
        {queue?.items.map(item => {
          const finished = item.turn_id && (item.run_status === 'stop' || item.run_status === 'steered')
          return <div className="chat-queued" key={item.client_message_id}>
            <div>
              <strong>{queue.paused ? '暂停 · ' : ''}{INTERACTION_STATUS_LABELS[item.status] ?? '状态待确认'} · 排队 {item.queue_position ?? '—'} · {item.intent === 'steer' ? '运行中纠正' : item.intent === 'follow_up' ? '完成后执行' : '新输入'}</strong>
              <p>{item.text}</p>
              {item.attachment_count ? <small>含 {item.attachment_count} 个附件，撤回消息不会删除附件。</small> : null}
              {finished
                ? <p>此回合已结束。恢复排队消息时将核对回执，请勿重复发送。</p>
                : !item.turn_id && item.reason === 'settings_unavailable' && <p className="text-failed">绑定的模型或权限已不可用。撤回此输入，修复设置后重新发送。</p>}
            </div>
            {!item.turn_id && <button className="editor-button" onClick={() => void action(() => client.chatWithdraw(workspace, sessionId, item.client_message_id, item.revision, commandId('withdraw')))}>撤回</button>}
          </div>
        })}
        {queue?.paused && <div className="chat-recovery-queue" role="status">
          {queue.items.length > 0 && <span>排队消息已暂停（{queue.items.length} 条）· {recoveringChat ? '请先恢复中断的对话' : '按顺序继续待发送消息'}</span>}
          {!recoveringChat && !active && !resumesChat && <button type="button" className="editor-button" onClick={()=>control('continue_queue')}>
            {queue.items.length > 0 ? '恢复排队消息' : '继续队列'}
          </button>}
          <button type="button" className="editor-button" onClick={inspectRecovery}>查看恢复状态</button>
        </div>}
        <RecoveryBanner client={client} workspace={workspace} session={sessionId} status={recoveryStatus} queuedCount={queue?.items.length ?? 0} onChanged={recoveryChanged} onNewSession={onNew} onReview={reviewRecovery}/>
        {notice && <p role="status" className="text-xs">{notice} <button onClick={()=>setNotice(null)}>关闭提示</button></p>}
        {error && <p role="alert" className="text-sm text-failed">{error}</p>}
        {draftError && <p role="alert" className="text-sm text-failed">{draftError}</p>}
        {planState.error && <p role="alert" className="text-sm text-failed">计划控制：{planState.error}</p>}

        {failed && <UncertainMessageBar label={`${pending ? '待发送 / 核对接纳' : '接纳未知 / 待重试'}：${failed.text}`} pending={pending} onRetry={() => void submit(failed)} onDiscard={() => void submit(failed, true)} />}
        {pendingEditHydrateOps.map(op => {
          const pendingAtts = activePendingOps.pendingAttachmentClones(op)
          return (
            <div
              key={`${op.commandId}:${op.targetBoundaryKey}`}
              className="selection-binding-card space-y-1.5"
              role="region"
              aria-label="待完成附件"
            >
              <div className="text-xs">
                {pendingAtts.length > 0
                  ? `已创建新对话，仍有未复制附件（${pendingAtts.map(a => a.name).join('、')}）`
                  : '已创建新对话。'}
              </div>
              <div className="text-xs text-secondary">待复制附件尚未完成，完成前暂不可自动发送</div>
              {pendingOpsSnap.storageRiskNotice && (
                <div className="text-xs text-secondary">{pendingOpsSnap.storageRiskNotice}</div>
              )}
              <div className="flex flex-wrap gap-2 pt-1">
                {pendingAtts.length > 0 && (
                  <button
                    type="button"
                    className="editor-button approval-primary-action"
                    disabled={editHydrateBusy}
                    onClick={() => void hydrateEditForkOp(op)}
                  >
                    重试未完成附件
                  </button>
                )}
                {op.parentSessionId === sessionId && op.resultSessionId && (
                  <button
                    type="button"
                    className="editor-button"
                    disabled={editHydrateBusy}
                    onClick={() => void openForkedChildSession(op)}
                  >
                    打开已创建的新对话
                  </button>
                )}
                <button
                  type="button"
                  className="editor-button"
                  disabled={editHydrateBusy}
                  onClick={() => activePendingOps.clearBusinessOp(op)}
                >
                  放弃待处理记录
                </button>
              </div>
            </div>
          )
        })}



        <ChatSettingsLoadError settings={settings}/>
        {!settings.ready && settings.value && !settings.error && (
          <div className="composer-status-row" role="status">
            <span>
              {hasUsableModel
                ? `${workspaceName ? `项目「${workspaceName}」` : '当前'}默认模型或权限不可用（历史对话仍可查看）`
                : `${workspaceName ? `项目「${workspaceName}」` : ''}还没有可用模型（历史对话仍可查看）`}
            </span>
            <button type="button" className="settings-warning" onClick={onSettings}>连接模型</button>
          </div>
        )}

        </div>
        {!acceptsInput && <p role="status" className="px-3 text-xs">工作流执行详情 · 此对话不接受普通输入。{(ownership?.origin_session_id || ownership?.root_session_id) && <button className="editor-button" onClick={()=>onSelectSession((ownership.origin_session_id ?? ownership.root_session_id)!)}>返回主对话</button>}</p>}
        {compactOpen && <section className="chat-inline-action" aria-label="压缩对话上下文">
          <h3>压缩对话上下文</h3>
          <p>仅在会话空闲时执行。原始历史仍保留；可填写希望保留的重点。</p>
          <textarea aria-label="压缩重点" className="workspace-input" maxLength={512} rows={3}
            value={compactInstructions} onChange={event => setCompactInstructions(event.target.value)} />
          <div className="flex flex-wrap gap-2">
            <button type="button" className="editor-button" disabled={busy || pending} onClick={submitCompact}>确认压缩</button>
            <button type="button" className="editor-button" disabled={busy || pending} onClick={() => { setCompactOpen(false); setCompactInstructions('') }}>取消</button>
          </div>
        </section>}
        <input ref={fileInput} type="file" multiple hidden aria-hidden="true" onChange={e => {if (e.target.files) attachments.add(e.target.files); e.target.value = ''}}/>
        {multipleExecutions && <SessionExecutionBar items={controlItems}
          onStop={stopExecution} onPause={pauseExecution} onResume={resumeExecution} canPauseChat={!!onPauseTurn}/>}
        <SessionComposer draft={draft} textareaRef={composerInput} selection={selection}
          intentValue={composerIntent} onIntentChange={setComposerIntent}
          renderAccessories={attachmentsAvailable ? text => <AttachmentComposer client={client} workspace={workspace} session={sessionId} text={text} onText={onText} attachments={attachments} imageSupported={imageSupported} disabled={inputLocked}/> : undefined}
          hasAttachments={attachments.entries.length>0} onFiles={files=>attachments.add(files)}
          canAttach={attachmentsAvailable} onPickFiles={() => fileInput.current?.click()}
          placeholder="描述任务，或输入 / 查看命令"
          tags={tags}
          permissionControl={
            <ChatPermissionTrigger
              triggerRef={selection.permissionTriggerRef}
              permission={settings.permission}
              presets={settings.permissionPresets}
              open={selection.activePanel === 'permission'}
              regionId={selection.regionId}
              hostAllowed={hostAllowed}
              unavailable={permissionUnavailable}
              onToggle={() => selection.toggle('permission')}
            />
          }
          modelControl={
            <ChatModelTrigger
              triggerRef={selection.modelTriggerRef}
              model={settings.model}
              catalog={settings.catalog}
              effort={settings.effort}
              efforts={settings.efforts}
              ready={settings.ready}
              loaded={!!settings.value}
              open={selection.activePanel === 'model'}
              regionId={selection.regionId}
              onToggle={() => selection.toggle('model')}
            />
          }
          onSend={send} active={!!active} running={!!stopTarget || stopping}
          stopping={stopping} pending={inputLocked}
          stopLabel={stopTarget?.kind === 'workflow' ? '停止并取消工作流' : stopTarget?.kind === 'planning' ? '取消生成计划' : undefined}
          stoppingLabel={execution?.executions.some(item => item.owner === 'workflow' && item.state === 'stopping')
            ? '正在取消工作流…' : execution?.executions.some(item => item.owner === 'planning' && item.state === 'stopping')
              ? '正在取消生成…' : undefined}
          primaryControl={composerPrimaryControl}
          ready={composerReady}
          capabilities={capabilities} commands={commands} onCommand={command} onStop={() => stopExecution()}/>
      </div></div>
    </>} />
  </section>
}
