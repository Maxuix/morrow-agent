import { formatApiError, isAmbiguousApiError, type ApiClient } from '../api/client'
import type {
  ArchivePreconditionWire,
  CommandReceiptLookup,
  SessionActionAvailability,
  SessionActionsResponse,
  SessionHealth,
  SessionLifecycle,
  SessionMetadata,
  SessionWire,
} from '../api/types'
import { commandId } from '../views/lib/editor'
import type { PendingBusinessOperation, PendingOperationsStore } from './pendingOperations'

export const TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE = '任务已取消，对话尚未归档'

export const SESSION_LIFECYCLE_LABELS: Record<SessionLifecycle, string> = {
  active: '进行中',
  archived: '已归档',
  deleted: '已删除',
}

export const SESSION_HEALTH_LABELS: Record<SessionHealth, string> = {
  ok: '正常',
  needs_recovery: '待恢复',
  quarantined: '已隔离',
  read_only: '只读',
}

export const TASK_STATUS_LABELS: Record<string, string> = {
  open: '进行中',
  queued: '排队中',
  running: '运行中',
  awaiting_approval: '待审批',
  awaiting_acceptance: '待验收',
  ready_for_acceptance: '待验收',
  waiting_for_provider: '等待模型服务',
  blocked: '受阻',
  completed: '已完成',
  accepted: '已验收',
  cancelled: '已取消',
  failed: '失败',
  abandoned: '已放弃',
  interrupted: '已中断',
  idle: '空闲',
}

export function formatTaskStatusLabel(status: string | null | undefined): string {
  if (!status) return '状态待确认'
  return Object.hasOwn(TASK_STATUS_LABELS, status) ? TASK_STATUS_LABELS[status]! : '状态待确认'
}

export type LifecycleGuidance =
  | 'none'
  | 'cancel_task'
  | 'view_run'
  | 'handle_queue'
  | 'view_workflow'
  | 'recover_session'
  | 'unarchive_first'

export interface ActionPresentation {
  allowed: boolean
  mode: string
  summary: string
  reasons: string[]
  healthWarning: string | null
  taskStatusLabel: string | null
  guidance: LifecycleGuidance
}

export interface SessionActionsPresentation {
  archive: ActionPresentation
  unarchive: ActionPresentation
  fork: ActionPresentation
}

export interface LifecycleConfirmSnapshot {
  workspaceId: string
  sessionId: string
  updatedAt: string
  endRecordId: string | null
  lifecycle: SessionLifecycle
  health: SessionHealth
  taskRunId: string | null
  taskRowVersion: number | null
  taskStatus: string | null
  cancelCommandId: string
  archiveCommandId: string
}

export interface PendingOpsContext {
  store: PendingOperationsStore
  coreInstanceId: string
}

export type LifecycleExecutionResult =
  | {
      status: 'archived' | 'unarchived'
      session: SessionWire
      disposition?: string
    }
  | {
      status: 'task_cancelled_archive_pending'
      message: string
      pendingOp: PendingBusinessOperation
      latestActions?: SessionActionsResponse
      error?: unknown
    }
  | {
      status: 'needs_reconfirm'
      reason: string
      message: string
      latestActions?: SessionActionsResponse
      receiptLookup?: CommandReceiptLookup
      error?: unknown
    }
  | {
      status: 'stale_conflict'
      message: string
      latestActions?: SessionActionsResponse
      error: unknown
    }
  | {
      status: 'response_lost'
      commandId: string
      message: string
      receiptLookup?: CommandReceiptLookup
      latestActions?: SessionActionsResponse
      pendingOp?: PendingBusinessOperation
      error: unknown
    }
  | {
      status: 'failed'
      message: string
      latestActions?: SessionActionsResponse
      error: unknown
    }

export type MetadataMutationResult =
  | { status: 'updated'; metadata: SessionMetadata }
  | {
      status: 'stale_conflict'
      message: string
      latestActions?: SessionActionsResponse
      draftTitle?: string
      error: unknown
    }
  | { status: 'failed'; message: string; error: unknown }

function extractReasonCode(reason: string | Record<string, unknown>): string {
  if (typeof reason === 'string') return reason
  if (typeof reason.code === 'string') return reason.code
  if (typeof reason.reason === 'string') return reason.reason
  return ''
}

function extractReasonCount(reason: string | Record<string, unknown>, fallback: number): number {
  if (typeof reason === 'object' && reason !== null && typeof reason.count === 'number') {
    return reason.count
  }
  return fallback
}

function formatHealthGuidance(health: SessionHealth, explicitWarning?: string | null): string | null {
  if (explicitWarning) return explicitWarning
  const map: Partial<Record<SessionHealth, string>> = {
    needs_recovery: '待恢复，请先恢复，不能以归档替代。',
    quarantined: '已隔离，请查看恢复说明。',
    read_only: '只读，不可修改或分叉。',
  }
  return map[health] ?? null
}

const REASON_DRIVING = { text: '正在执行任务，请稍后再试。', guidance: 'view_run' as const }
const REASON_WORKFLOW = { text: '关联活动工作流，请先处理。', guidance: 'view_workflow' as const }
const REASON_EXEC_SESSION = { text: '工作流执行子会话，不可直接操作。', guidance: 'view_workflow' as const }
const REASON_ARCHIVED = { text: '已归档，可先恢复。', guidance: 'unarchive_first' as const }
const REASON_NO_TURN = { text: '暂无已完成轮次，不可分叉。', guidance: 'none' as const }

const STATIC_REASONS: Record<string, { text: string; guidance: LifecycleGuidance }> = {
  driving: REASON_DRIVING,
  active_run: REASON_DRIVING,
  running: REASON_DRIVING,
  active_workflow: REASON_WORKFLOW,
  active_workflow_runs: REASON_WORKFLOW,
  workflow_owned: REASON_WORKFLOW,
  execution_session: REASON_EXEC_SESSION,
  not_user_session: REASON_EXEC_SESSION,
  workflow_execution_session: REASON_EXEC_SESSION,
  already_archived: REASON_ARCHIVED,
  archived: REASON_ARCHIVED,
  not_archived: { text: '活动状态，无需恢复。', guidance: 'none' },
  deleted: { text: '对话已删除。', guidance: 'none' },
  no_closed_turn: REASON_NO_TURN,
  empty_history: REASON_NO_TURN,
  open_turn: { text: '存在未闭合轮次，请先恢复。', guidance: 'recover_session' },
}

function formatSingleReason(
  raw: string | Record<string, unknown>,
  actionsRes: SessionActionsResponse,
): { text: string; guidance: LifecycleGuidance } {
  const code = extractReasonCode(raw)
  const taskLabel = actionsRes.current_task ? formatTaskStatusLabel(actionsRes.current_task.status) : null
  const queueCount = extractReasonCount(raw, actionsRes.queued_input_count)

  if (code === 'cancellable_task' || code === 'open_task') {
    return {
      text: taskLabel ? `任务「${taskLabel}」，先取消再归档。` : '存在未结任务，需先取消再归档。',
      guidance: 'cancel_task',
    }
  }
  if (code === 'queued_inputs' || code === 'queued_input' || code === 'pending_inputs') {
    return {
      text: queueCount > 0 ? `当前有 ${queueCount} 条排队输入，请先处理。` : '存在排队输入，请先处理队列。',
      guidance: 'handle_queue',
    }
  }
  if (/^(health_)?(needs_recovery|quarantined|read_only)$/.test(code) || code === 'unhealthy') {
    return { text: formatHealthGuidance(actionsRes.session.health) ?? '会话异常，请先恢复。', guidance: 'recover_session' }
  }
  if (code === 'uncancellable_task' || code === 'task_not_cancellable') {
    return { text: taskLabel ? `任务「${taskLabel}」暂不可取消。` : '任务暂不可取消。', guidance: 'view_run' }
  }
  if (Object.hasOwn(STATIC_REASONS, code)) return STATIC_REASONS[code]!
  if (typeof raw === 'object' && raw !== null && typeof raw.message === 'string') return { text: raw.message, guidance: 'none' }
  return { text: '当前不可操作。', guidance: 'none' }
}

export function describeSessionAction(
  actionName: 'archive' | 'unarchive' | 'fork',
  actionsRes: SessionActionsResponse,
): ActionPresentation {
  const availability: SessionActionAvailability = actionsRes.actions[actionName]
  const taskStatusLabel = actionsRes.current_task
    ? formatTaskStatusLabel(actionsRes.current_task.status)
    : null
  const healthWarning = formatHealthGuidance(
    actionsRes.session.health,
    availability.health_warning,
  )

  const s = actionsRes.session
  const formatted = availability.reasons.map(reason => formatSingleReason(reason, actionsRes))
  if (!formatted.length && !availability.allowed) {
    const code =
      s.health !== 'ok' ? s.health
      : actionsRes.driving ? 'driving'
      : actionsRes.queued_input_count > 0 ? 'queued_inputs'
      : actionsRes.active_workflow_runs.length ? 'active_workflow'
      : !actionsRes.is_user_session ? 'execution_session'
      : actionName === 'unarchive' && s.lifecycle !== 'archived' ? 'not_archived'
      : actionName === 'archive' && s.lifecycle === 'archived' ? 'already_archived'
      : ''
    formatted.push(code ? formatSingleReason(code, actionsRes) : { text: '当前不可操作。', guidance: 'none' })
  }

  const reasons = formatted.map((item) => item.text)
  let guidance: LifecycleGuidance =
    formatted.find((item) => item.guidance !== 'none')?.guidance ?? 'none'

  let summary: string
  if (availability.allowed && actionName === 'archive' && availability.mode === 'cancel_task_first') {
    guidance = 'cancel_task'
    summary = taskStatusLabel ? `任务「${taskStatusLabel}」，先取消再归档。` : '将先取消任务再归档。'
  } else if (availability.allowed && actionName === 'archive') {
    summary = '可直接归档。'
  } else if (availability.allowed && actionName === 'unarchive') {
    summary = healthWarning ? `可恢复；${healthWarning}` : '可恢复为活动状态。'
  } else if (availability.allowed && actionName === 'fork') {
    summary = '可从合法历史边界创建新对话。'
  } else {
    summary = reasons[0] ?? healthWarning ?? '当前不可操作。'
  }

  return {
    allowed: availability.allowed,
    mode: availability.mode,
    summary,
    reasons,
    healthWarning,
    taskStatusLabel,
    guidance,
  }
}

export function describeSessionActions(
  actionsRes: SessionActionsResponse,
): SessionActionsPresentation {
  return {
    archive: describeSessionAction('archive', actionsRes),
    unarchive: describeSessionAction('unarchive', actionsRes),
    fork: describeSessionAction('fork', actionsRes),
  }
}

export function createLifecycleConfirmSnapshot(options: {
  workspaceId: string
  actions: SessionActionsResponse
  endRecordId?: string | null
  cancelCommandId?: string
  archiveCommandId?: string
}): LifecycleConfirmSnapshot {
  const { workspaceId, actions } = options
  const actionKind = actions.session.lifecycle === 'archived' ? 'unarchive' : 'archive'
  return {
    workspaceId,
    sessionId: actions.session.session_id,
    updatedAt: actions.session.updated_at,
    endRecordId: actions.session.last_record_id !== undefined ? actions.session.last_record_id : options.endRecordId ?? null,
    lifecycle: actions.session.lifecycle,
    health: actions.session.health,
    taskRunId: actions.current_task?.task_run_id ?? actions.session.current_task_run_id ?? null,
    taskRowVersion: actions.current_task?.row_version ?? null,
    taskStatus: actions.current_task?.status ?? null,
    cancelCommandId: options.cancelCommandId ?? commandId('close_task'),
    archiveCommandId: options.archiveCommandId ?? commandId(actionKind),
  }
}

export function isStaleConflictError(error: unknown): boolean {
  const c = (error && typeof error === 'object' ? error : null) as { status?: unknown; code?: unknown } | null
  return Boolean(c && (c.status === 409 || c.code === 'stale' || c.code === 'conflict'))
}

// ambiguous check imported from api/client

function isTrustedPrecondition(
  precondition: ArchivePreconditionWire | null | undefined,
  expectedSessionId: string,
): precondition is ArchivePreconditionWire {
  return (
    Boolean(precondition) &&
    typeof precondition!.session_id === 'string' &&
    precondition!.session_id === expectedSessionId &&
    typeof precondition!.updated_at === 'string' &&
    precondition!.updated_at.length > 0
  )
}

function lifecycleBoundaryKey(
  action: 'archive' | 'unarchive',
  updatedAt: string,
  endRecordId: string | null,
): string {
  return `${action}:${updatedAt}:${endRecordId ?? 'none'}`
}

async function tryOrUndefined<T>(fn: () => Promise<T>): Promise<T | undefined> {
  try { return await fn() } catch { return undefined }
}

function safeGetSessionActions(client: Pick<ApiClient, 'sessionActions'>, workspaceId: string, sessionId: string) {
  return tryOrUndefined(() => client.sessionActions(workspaceId, sessionId))
}

function safeGetCommandReceipt(client: Pick<ApiClient, 'commandReceipt'>, workspaceId: string, cmdId: string) {
  return tryOrUndefined(() => client.commandReceipt(workspaceId, cmdId))
}

function receiptMatchesLifecycle(
  lookup: CommandReceiptLookup | undefined,
  action: 'archive' | 'unarchive',
  sessionId: string,
  cmdId: string,
): boolean {
  const receipt = lookup?.found ? lookup.receipt : null
  if (!receipt) return false
  const expectedOp = action === 'archive' ? 'session_archive' : 'session_unarchive'
  return (
    receipt.command_id === cmdId &&
    receipt.operation === expectedOp &&
    receipt.result_kind === 'session' &&
    receipt.result_id === sessionId
  )
}

function buildPendingArchiveOp(
  snapshot: LifecycleConfirmSnapshot,
  precondition: ArchivePreconditionWire,
  cancelledTaskRowVersion: number | null,
  coreInstanceId: string,
  boundaryKey: string,
): PendingBusinessOperation {
  const now = new Date().toISOString()
  return {
    coreInstanceId,
    workspaceId: snapshot.workspaceId,
    parentSessionId: snapshot.sessionId,
    opKind: 'archive',
    targetBoundaryKey: boundaryKey,
    commandId: snapshot.cancelCommandId,
    phase: 'task_cancelled_archive_pending',
    expectedUpdatedAt: precondition.updated_at,
    expectedEndRecordId: precondition.end_record_id ?? undefined,
    cancelCommandId: snapshot.cancelCommandId,
    cancelTaskId: snapshot.taskRunId ?? undefined,
    cancelTaskRowVersion: cancelledTaskRowVersion ?? undefined,
    archiveCommandId: snapshot.archiveCommandId,
    archivePrecondition: precondition,
    createdAt: now,
    updatedAt: now,
  }
}

async function probeLifecycleReplay(
  client: Pick<ApiClient, 'sessionActions' | 'commandReceipt'>,
  workspaceId: string,
  sessionId: string,
  action: 'archive' | 'unarchive',
  cmdId: string,
): Promise<{
  replayed: SessionWire | null
  receiptLookup: CommandReceiptLookup | undefined
  latestActions: SessionActionsResponse | undefined
}> {
  const [receiptLookup, latestActions] = await Promise.all([
    safeGetCommandReceipt(client, workspaceId, cmdId),
    safeGetSessionActions(client, workspaceId, sessionId),
  ])
  const expectedLifecycle: SessionLifecycle = action === 'archive' ? 'archived' : 'active'
  const replayed =
    receiptMatchesLifecycle(receiptLookup, action, sessionId, cmdId) &&
    latestActions?.session.lifecycle === expectedLifecycle
      ? latestActions.session
      : null
  return { replayed, receiptLookup, latestActions }
}

export async function executeSessionLifecycle(params: {
  client: Pick<
    ApiClient,
    'sessionActions' | 'cancelTaskInWorkspace' | 'sessionLifecycle' | 'commandReceipt'
  >
  snapshot: LifecycleConfirmSnapshot
  action: 'archive' | 'unarchive'
  requireCancelFirst?: boolean
  pending?: PendingOpsContext
}): Promise<LifecycleExecutionResult> {
  const { client, snapshot, action, pending } = params
  const { workspaceId, sessionId } = snapshot
  const store = pending?.store
  const shouldCancelFirst =
    action === 'archive' && (params.requireCancelFirst ?? snapshot.taskRunId !== null)
  const boundaryKey = lifecycleBoundaryKey(action, snapshot.updatedAt, snapshot.endRecordId)
  const fetchLatest = () => safeGetSessionActions(client, workspaceId, sessionId)
  const reconfirm = async (
    reason: string,
    message: string,
    op?: PendingBusinessOperation,
    extra?: { receiptLookup?: CommandReceiptLookup; error?: unknown },
  ): Promise<LifecycleExecutionResult> => {
    if (op) store?.updateBusinessOp(op, { phase: 'needs_confirm' })
    return {
      status: 'needs_reconfirm',
      reason,
      message,
      latestActions: await fetchLatest(),
      ...extra,
    }
  }

  if (shouldCancelFirst) {
    if (!snapshot.taskRunId || snapshot.taskRowVersion === null) {
      return reconfirm('missing_task_version', '缺任务版本，请重确认。')
    }

    const submittedOp = store?.recordBusinessOp({
      coreInstanceId: pending!.coreInstanceId,
      workspaceId,
      parentSessionId: sessionId,
      opKind: 'archive',
      targetBoundaryKey: boundaryKey,
      commandId: snapshot.cancelCommandId,
      phase: 'submitted',
      expectedUpdatedAt: snapshot.updatedAt,
      expectedEndRecordId: snapshot.endRecordId ?? undefined,
      cancelCommandId: snapshot.cancelCommandId,
      cancelTaskId: snapshot.taskRunId,
      cancelTaskRowVersion: snapshot.taskRowVersion,
      archiveCommandId: snapshot.archiveCommandId,
    })

    let cancelRes: Awaited<ReturnType<ApiClient['cancelTaskInWorkspace']>>
    try {
      cancelRes = await client.cancelTaskInWorkspace(
        workspaceId,
        snapshot.taskRunId,
        snapshot.taskRowVersion,
        snapshot.cancelCommandId,
        {
          session_id: sessionId,
          expected_updated_at: snapshot.updatedAt,
          expected_end_record_id: snapshot.endRecordId,
        },
      )
    } catch (error) {
      if (isStaleConflictError(error)) {
        if (submittedOp) store?.clearBusinessOp(submittedOp)
        return { status: 'stale_conflict', message: '状态已变，请确认。', latestActions: await fetchLatest(), error }
      }
      if (isAmbiguousApiError(error)) {
        const [receiptLookup, latestActions] = await Promise.all([safeGetCommandReceipt(client, workspaceId, snapshot.cancelCommandId), fetchLatest()])
        if (submittedOp) store?.updateBusinessOp(submittedOp, { phase: 'needs_confirm' })
        return { status: 'needs_reconfirm', reason: 'cancel_response_lost', message: '取消响应丢失，请重确认。', latestActions, receiptLookup, error }
      }
      if (submittedOp) store?.clearBusinessOp(submittedOp)
      return { status: 'failed', message: formatApiError(error, '取消任务失败'), latestActions: await fetchLatest(), error }
    }

    const precondition = cancelRes.archive_precondition
    if (!isTrustedPrecondition(precondition, sessionId)) {
      return reconfirm('missing_archive_precondition', '缺归档版本，请重确认。', submittedOp)
    }

    const nextTaskVersion = cancelRes.task?.row_version ?? snapshot.taskRowVersion
    const pendingOp =
      (submittedOp
        ? store?.updateBusinessOp(submittedOp, {
            phase: 'task_cancelled_archive_pending',
            archivePrecondition: precondition,
            cancelTaskRowVersion: nextTaskVersion,
            expectedUpdatedAt: precondition.updated_at,
            expectedEndRecordId: precondition.end_record_id ?? undefined,
          })
        : null) ??
      buildPendingArchiveOp(snapshot, precondition, nextTaskVersion, pending?.coreInstanceId ?? 'active', boundaryKey)

    try {
      const archiveRes = await client.sessionLifecycle(workspaceId, sessionId, 'archive', precondition.updated_at, snapshot.archiveCommandId)
      store?.clearBusinessOp(pendingOp)
      return { status: 'archived', session: archiveRes.session, disposition: archiveRes.disposition }
    } catch (error) {
      return { status: 'task_cancelled_archive_pending', message: TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE, pendingOp, latestActions: await fetchLatest(), error }
    }
  }

  const submittedOp = store?.recordBusinessOp({
    coreInstanceId: pending!.coreInstanceId,
    workspaceId,
    parentSessionId: sessionId,
    opKind: action,
    targetBoundaryKey: boundaryKey,
    commandId: snapshot.archiveCommandId,
    phase: 'submitted',
    expectedUpdatedAt: snapshot.updatedAt,
    expectedEndRecordId: snapshot.endRecordId ?? undefined,
    archiveCommandId: snapshot.archiveCommandId,
  })
  return submitLifecycleMutation({
    client,
    workspaceId,
    sessionId,
    action,
    updatedAt: snapshot.updatedAt,
    commandId: snapshot.archiveCommandId,
    pendingOp: submittedOp,
    pendingStore: store,
    staleMessage: '状态已更新，请重试。',
    lostResult: (receiptLookup, latestActions, error) => ({
      status: 'response_lost',
      commandId: snapshot.archiveCommandId,
      message: '响应丢失，可核对或重试。',
      receiptLookup,
      latestActions,
      pendingOp: submittedOp,
      error,
    }),
    onFail: (error, latestActions) => ({
      status: 'failed',
      message: formatApiError(error, action === 'archive' ? '归档失败' : '恢复失败'),
      latestActions,
      error,
    }),
  })
}

async function submitLifecycleMutation(params: {
  client: Pick<ApiClient, 'sessionLifecycle' | 'commandReceipt' | 'sessionActions'>
  workspaceId: string
  sessionId: string
  action: 'archive' | 'unarchive'
  updatedAt: string
  commandId: string
  pendingOp?: PendingBusinessOperation
  pendingStore?: PendingOperationsStore
  onStale?: 'needs_confirm' | 'clear'
  staleMessage: string
  lostResult: (
    receiptLookup: CommandReceiptLookup | undefined,
    latestActions: SessionActionsResponse | undefined,
    error: unknown,
  ) => LifecycleExecutionResult
  onFail: (error: unknown, latestActions: SessionActionsResponse | undefined) => LifecycleExecutionResult
}): Promise<LifecycleExecutionResult> {
  const { client, workspaceId, sessionId, action, updatedAt, commandId, pendingOp, pendingStore } = params
  const okStatus = action === 'archive' ? 'archived' : 'unarchived'
  const settleFailOp = () => {
    if (!pendingOp) return
    if (params.onStale === 'needs_confirm') pendingStore?.updateBusinessOp(pendingOp, { phase: 'needs_confirm' })
    else pendingStore?.clearBusinessOp(pendingOp)
  }

  try {
    const res = await client.sessionLifecycle(workspaceId, sessionId, action, updatedAt, commandId)
    if (pendingOp) pendingStore?.clearBusinessOp(pendingOp)
    return { status: okStatus, session: res.session, disposition: res.disposition }
  } catch (error) {
    if (isStaleConflictError(error)) {
      settleFailOp()
      return {
        status: 'stale_conflict',
        message: params.staleMessage,
        latestActions: await safeGetSessionActions(client, workspaceId, sessionId),
        error,
      }
    }
    if (isAmbiguousApiError(error)) {
      const { replayed, receiptLookup, latestActions } = await probeLifecycleReplay(
        client,
        workspaceId,
        sessionId,
        action,
        commandId,
      )
      if (replayed) {
        if (pendingOp) pendingStore?.clearBusinessOp(pendingOp)
        return { status: okStatus, session: replayed, disposition: 'replay' }
      }
      return params.lostResult(receiptLookup, latestActions, error)
    }
    settleFailOp()
    return params.onFail(error, await safeGetSessionActions(client, workspaceId, sessionId))
  }
}

function checkArchiveRetryInvariants(
  actionsRes: SessionActionsResponse,
  precondition: ArchivePreconditionWire,
): string | null {
  if (actionsRes.session.lifecycle !== 'active') return 'lifecycle_changed'
  if (actionsRes.session.health !== 'ok') return 'session_unhealthy'
  if (actionsRes.session.current_task_run_id !== null || actionsRes.current_task !== null) return 'new_or_active_task_present'
  if (actionsRes.driving) return 'session_driving'
  if (actionsRes.queued_input_count > 0) return 'queued_inputs_present'
  if (!actionsRes.is_user_session) return 'not_user_session'
  if (actionsRes.active_workflow_runs?.length) return 'active_workflow_present'
  if (!actionsRes.actions.archive.allowed || actionsRes.actions.archive.mode === 'cancel_task_first') return 'archive_action_not_ready'
  if (actionsRes.session.updated_at !== precondition.updated_at) return 'session_version_drifted'
  if (actionsRes.session.last_record_id !== precondition.end_record_id) return 'history_end_drifted'
  return null
}

/**
 * Safely resume ONLY the `archive` step after a prior `cancelTaskInWorkspace`
 * succeeded and left `task_cancelled_archive_pending`. Never re-cancels or
 * substitutes a newer `updated_at`.
 */
export async function retryPendingArchive(
  client: Pick<ApiClient, 'sessionActions' | 'commandReceipt' | 'sessionLifecycle'>,
  pendingOp: PendingBusinessOperation,
  pendingStore?: PendingOperationsStore,
): Promise<LifecycleExecutionResult> {
  const precondition = pendingOp.archivePrecondition
  const archiveCommandId = pendingOp.archiveCommandId ?? pendingOp.commandId

  if (!isTrustedPrecondition(precondition, pendingOp.parentSessionId)) {
    pendingStore?.updateBusinessOp(pendingOp, { phase: 'needs_confirm' })
    const latestActions = await safeGetSessionActions(
      client,
      pendingOp.workspaceId,
      pendingOp.parentSessionId,
    )
    return {
      status: 'needs_reconfirm',
      reason: 'missing_archive_precondition',
      message: '缺归档版本，请重确认。',
      latestActions,
    }
  }

  let actionsRes: SessionActionsResponse
  try {
    actionsRes = await client.sessionActions(pendingOp.workspaceId, pendingOp.parentSessionId)
  } catch (error) {
    return { status: 'task_cancelled_archive_pending', message: TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE, pendingOp, error }
  }

  const receiptLookup = await safeGetCommandReceipt(client, pendingOp.workspaceId, archiveCommandId)
  if (receiptMatchesLifecycle(receiptLookup, 'archive', pendingOp.parentSessionId, archiveCommandId) && actionsRes.session.lifecycle === 'archived') {
    pendingStore?.clearBusinessOp(pendingOp)
    return { status: 'archived', session: actionsRes.session, disposition: 'replay' }
  }

  const violation = checkArchiveRetryInvariants(actionsRes, precondition)
  if (violation !== null) {
    pendingStore?.updateBusinessOp(pendingOp, { phase: 'needs_confirm' })
    return {
      status: 'needs_reconfirm',
      reason: violation,
      message: '状态已变，请重确认。',
      latestActions: actionsRes,
      receiptLookup,
    }
  }

  return submitLifecycleMutation({
    client,
    workspaceId: pendingOp.workspaceId,
    sessionId: pendingOp.parentSessionId,
    action: 'archive',
    updatedAt: precondition.updated_at,
    commandId: archiveCommandId,
    pendingOp,
    pendingStore,
    onStale: 'needs_confirm',
    staleMessage: '版本已变，请重确认。',
    lostResult: (_receiptLookup, latestActions, error) => ({
      status: 'task_cancelled_archive_pending',
      message: TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE,
      pendingOp,
      latestActions,
      error,
    }),
    onFail: (error, latestActions) => ({
      status: 'needs_reconfirm',
      reason: 'archive_rejected',
      message: formatApiError(error, '归档被拒，请重确认。'),
      latestActions,
      error,
    }),
  })
}

export async function updateSessionMetadataSafely(params: {
  client: Pick<ApiClient, 'sessionMetadata' | 'sessionActions'>
  workspaceId: string
  sessionId: string
  expectedRevision: number
  title?: string
  pinned?: boolean
  commandId?: string
}): Promise<MetadataMutationResult> {
  const { client, workspaceId, sessionId, expectedRevision, title, pinned } = params
  const cmdId = params.commandId ?? commandId(title !== undefined ? 'title' : 'pin')
  try {
    const res = await client.sessionMetadata(workspaceId, sessionId, {
      command_id: cmdId,
      expected_revision: expectedRevision,
      ...(title !== undefined ? { title } : {}),
      ...(pinned !== undefined ? { pinned } : {}),
    })
    return { status: 'updated', metadata: res.metadata }
  } catch (error) {
    if (isStaleConflictError(error)) {
      const latestActions = await safeGetSessionActions(client, workspaceId, sessionId)
      return {
        status: 'stale_conflict',
        message: '对话已更新，已保留输入。',
        latestActions,
        ...(title !== undefined ? { draftTitle: title } : {}),
        error,
      }
    }
    return {
      status: 'failed',
      message: formatApiError(error, '保存会话设置失败'),
      error,
    }
  }
}
