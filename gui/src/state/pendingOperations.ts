import type { ApiClient, WorkspaceEntry, WorkspaceList } from '../api/client'
import type { ArchivePreconditionWire, CommandReceiptLookup } from '../api/types'
import { createBrowserSafeStorage, type SafeStorage, type StorageStatus } from './storage'

export const PENDING_BUSINESS_OPS_STORAGE_KEY = 'morrow.pending.business_ops.v1'
export const PENDING_WORKSPACE_OPS_STORAGE_KEY = 'morrow.pending.workspace_ops.v1'

export type PendingBusinessOpKind = 'fork' | 'edit_fork' | 'archive' | 'unarchive'

export type PendingBusinessOpPhase =
  | 'submitted'
  | 'task_cancelled_archive_pending'
  | 'forked_pending_hydrate'
  | 'completed'
  | 'needs_confirm'

export interface PendingAttachmentClone {
  attachmentId: string
  name: string
  cloneCommandId: string
  completed: boolean
  clonedAttachmentId?: string
}

export interface PendingBusinessOpKeyParts {
  coreInstanceId: string
  workspaceId: string
  parentSessionId: string
  opKind: PendingBusinessOpKind
  targetBoundaryKey: string
}

export interface PendingBusinessOperation extends PendingBusinessOpKeyParts {
  commandId: string
  phase: PendingBusinessOpPhase
  resultSessionId?: string
  checkpointId?: string
  editRecordId?: string
  expectedEndRecordId?: string
  expectedUpdatedAt?: string
  cancelCommandId?: string
  cancelTaskId?: string
  cancelTaskRowVersion?: number
  archiveCommandId?: string
  archivePrecondition?: ArchivePreconditionWire
  attachments?: PendingAttachmentClone[]
  createdAt: string
  updatedAt: string
}

export interface RecordPendingBusinessOpInput extends PendingBusinessOpKeyParts {
  commandId: string
  phase?: PendingBusinessOpPhase
  resultSessionId?: string
  checkpointId?: string
  editRecordId?: string
  expectedEndRecordId?: string
  expectedUpdatedAt?: string
  cancelCommandId?: string
  cancelTaskId?: string
  cancelTaskRowVersion?: number
  archiveCommandId?: string
  archivePrecondition?: ArchivePreconditionWire
  attachments?: PendingAttachmentClone[]
  createdAt?: string
  updatedAt?: string
}

export type PendingWorkspaceOpKind = 'register_open' | 'register_create' | 'relink' | 'remove'

export interface PendingWorkspaceOpKeyParts {
  coreInstanceId: string
  receiptOwnerId: string
  operation: PendingWorkspaceOpKind
  commandId: string
}

export interface PendingWorkspaceOperation extends PendingWorkspaceOpKeyParts {
  workspaceId?: string
  expectedRevision: number
  createdAt: string
}

export interface RecordPendingWorkspaceOpInput extends PendingWorkspaceOpKeyParts {
  workspaceId?: string
  expectedRevision: number
  createdAt?: string
}

export interface PendingOperationsSnapshot {
  revision: number
  businessOps: PendingBusinessOperation[]
  workspaceOps: PendingWorkspaceOperation[]
  storageStatus: StorageStatus
  storageDegraded: boolean
  storageRiskNotice: string | null
}

export interface PendingBusinessOpFilter {
  coreInstanceId?: string
  workspaceId?: string
  parentSessionId?: string
  opKind?: PendingBusinessOpKind
  phases?: readonly PendingBusinessOpPhase[]
  includeCompleted?: boolean
}

export type BusinessReconcileTarget = 'primary' | 'cancel' | 'archive'

export type BusinessReconcileResult =
  | {
      status: 'confirmed'
      receipt: NonNullable<CommandReceiptLookup['receipt']>
      resultSessionId: string | null
      op: PendingBusinessOperation
    }
  | {
      status: 'unconfirmed_same_instance'
      canRetrySameCommand: true
      op: PendingBusinessOperation
    }
  | {
      status: 'instance_changed_unverified'
      canRetrySameCommand: false
      receipt: CommandReceiptLookup['receipt']
      op: PendingBusinessOperation
    }
  | {
      status: 'receipt_mismatch'
      canRetrySameCommand: false
      receipt: NonNullable<CommandReceiptLookup['receipt']>
      op: PendingBusinessOperation
    }

export type WorkspaceReconcileResult =
  | {
      status: 'confirmed'
      receipt: {
        command_id: string
        operation: string
        result_kind: string | null
        result_id: string | null
        created_at: string
      }
      workspace: WorkspaceEntry | null
      workspaces: WorkspaceList
      op: PendingWorkspaceOperation
    }
  | {
      status: 'mismatched'
      receipt: {
        command_id: string
        operation: string
        result_kind: string | null
        result_id: string | null
        created_at: string
      }
      op: PendingWorkspaceOperation
    }
  | {
      status: 'unconfirmed_same_instance'
      workspaces: WorkspaceList
      hasExactParams: true
      op: PendingWorkspaceOperation
    }
  | {
      status: 'needs_path_reselection'
      workspaces: WorkspaceList
      hasExactParams: false
      op: PendingWorkspaceOperation
    }
  | {
      status: 'instance_changed_reconcile_list'
      workspaces: WorkspaceList
      hasExactParams: false
      op: PendingWorkspaceOperation
    }

export interface PendingOperationsStoreOptions {
  storage?: SafeStorage
  now?: () => string
}

const VALID_BUSINESS_OP_KINDS = new Set<PendingBusinessOpKind>(['fork', 'edit_fork', 'archive', 'unarchive'])
const VALID_BUSINESS_OP_PHASES = new Set<PendingBusinessOpPhase>(['submitted', 'task_cancelled_archive_pending', 'forked_pending_hydrate', 'completed', 'needs_confirm'])
const VALID_WORKSPACE_OP_KINDS = new Set<PendingWorkspaceOpKind>(['register_open', 'register_create', 'relink', 'remove'])
const BIZ_REQ_STR = ['coreInstanceId', 'workspaceId', 'parentSessionId', 'targetBoundaryKey', 'commandId', 'createdAt', 'updatedAt'] as const
const BIZ_OPT_STR = ['resultSessionId', 'checkpointId', 'editRecordId', 'expectedEndRecordId', 'expectedUpdatedAt', 'cancelCommandId', 'cancelTaskId', 'archiveCommandId'] as const
const WS_REQ_STR = ['coreInstanceId', 'receiptOwnerId', 'commandId', 'createdAt'] as const

export function businessOperationKey(parts: PendingBusinessOpKeyParts): string {
  return JSON.stringify([
    parts.coreInstanceId,
    parts.workspaceId,
    parts.parentSessionId,
    parts.opKind,
    parts.targetBoundaryKey,
  ])
}

export function workspaceOperationKey(parts: PendingWorkspaceOpKeyParts): string {
  return JSON.stringify([
    parts.coreInstanceId,
    parts.receiptOwnerId,
    parts.operation,
    parts.commandId,
  ])
}

export function isAutoResumablePhase(phase: PendingBusinessOpPhase): boolean {
  return (
    phase === 'submitted' ||
    phase === 'task_cancelled_archive_pending' ||
    phase === 'forked_pending_hydrate'
  )
}

export function formatStorageRiskNotice(status: StorageStatus): string | null {
  return status.persistent
    ? null
    : `浏览器会话${status.reason === 'quota' ? '存储空间已满' : '存储不可用'}，待核对记录仅保留内存，刷新不可恢复。`
}

function sanitizeAttachmentName(raw: string): string {
  return raw.replaceAll('\\', '/').split('/').filter(Boolean).at(-1) ?? 'attachment'
}

function sanitizePrecondition(raw: unknown): ArchivePreconditionWire | undefined {
  if (!isPlainRec(raw) || typeof raw.session_id !== 'string' || typeof raw.updated_at !== 'string') return undefined
  return {
    session_id: raw.session_id,
    updated_at: raw.updated_at,
    end_record_id: typeof raw.end_record_id === 'string' ? raw.end_record_id : null,
  }
}

function sanitizeAttachments(raw: unknown): PendingAttachmentClone[] | undefined {
  if (!Array.isArray(raw)) return undefined
  const out: PendingAttachmentClone[] = []
  for (const item of raw) {
    if (!isPlainRec(item) || typeof item.attachmentId !== 'string' || typeof item.name !== 'string' || typeof item.cloneCommandId !== 'string' || typeof item.completed !== 'boolean') continue
    out.push({
      attachmentId: item.attachmentId,
      name: sanitizeAttachmentName(item.name),
      cloneCommandId: item.cloneCommandId,
      completed: item.completed,
      ...(typeof item.clonedAttachmentId === 'string' ? { clonedAttachmentId: item.clonedAttachmentId } : {}),
    })
  }
  return out
}

/**
 * Strict allowlist projection for persisted business operations.
 * Message text, user input, file paths, attachment bytes, and credentials
 * are never copied into the persisted record.
 */
function isPlainRec(raw: unknown): raw is Record<string, unknown> {
  return Boolean(raw) && typeof raw === 'object' && !Array.isArray(raw)
}

function sanitizeBusinessOperation(raw: unknown): PendingBusinessOperation | null {
  if (!isPlainRec(raw)) return null
  if (
    BIZ_REQ_STR.some(k => typeof raw[k] !== 'string') ||
    !VALID_BUSINESS_OP_KINDS.has(raw.opKind as PendingBusinessOpKind) ||
    !VALID_BUSINESS_OP_PHASES.has(raw.phase as PendingBusinessOpPhase)
  ) return null
  const clean: Record<string, unknown> = { opKind: raw.opKind, phase: raw.phase }
  for (const k of BIZ_REQ_STR) clean[k] = raw[k]
  for (const k of BIZ_OPT_STR) if (typeof raw[k] === 'string') clean[k] = raw[k]
  if (typeof raw.cancelTaskRowVersion === 'number' && Number.isFinite(raw.cancelTaskRowVersion)) {
    clean.cancelTaskRowVersion = raw.cancelTaskRowVersion
  }
  const precondition = sanitizePrecondition(raw.archivePrecondition)
  if (precondition) clean.archivePrecondition = precondition
  const attachments = sanitizeAttachments(raw.attachments)
  if (attachments) clean.attachments = attachments
  return clean as unknown as PendingBusinessOperation
}

function sanitizeWorkspaceOperation(raw: unknown): PendingWorkspaceOperation | null {
  if (!isPlainRec(raw)) return null
  if (
    WS_REQ_STR.some(k => typeof raw[k] !== 'string') ||
    typeof raw.expectedRevision !== 'number' ||
    !Number.isFinite(raw.expectedRevision) ||
    !VALID_WORKSPACE_OP_KINDS.has(raw.operation as PendingWorkspaceOpKind)
  ) return null
  const clean: Record<string, unknown> = { operation: raw.operation, expectedRevision: raw.expectedRevision }
  for (const k of WS_REQ_STR) clean[k] = raw[k]
  if (typeof raw.workspaceId === 'string') clean.workspaceId = raw.workspaceId
  return clean as unknown as PendingWorkspaceOperation
}

function readPersistedList<T>(
  storage: Pick<Storage, 'getItem'>,
  key: string,
  sanitize: (item: unknown) => T | null,
): T[] {
  try {
    const raw = storage.getItem(key)
    const parsed: unknown = raw ? JSON.parse(raw) : null
    return Array.isArray(parsed) ? parsed.map(sanitize).filter((v): v is T => v !== null) : []
  } catch {
    return []
  }
}

function expectedOperationForReceipt(
  op: PendingBusinessOperation,
  target: BusinessReconcileTarget,
): { operation: string; resultKind: 'session' | 'task'; commandId: string } {
  if (op.opKind === 'fork' || op.opKind === 'edit_fork') return { operation: 'chat_fork', resultKind: 'session', commandId: op.commandId }
  if (op.opKind === 'unarchive') return { operation: 'session_unarchive', resultKind: 'session', commandId: op.archiveCommandId ?? op.commandId }
  return target === 'cancel'
    ? { operation: 'task_cancel', resultKind: 'task', commandId: op.cancelCommandId ?? op.commandId }
    : { operation: 'session_archive', resultKind: 'session', commandId: op.archiveCommandId ?? op.commandId }
}

function receiptMatchesBusinessOp(
  op: PendingBusinessOperation,
  r: NonNullable<CommandReceiptLookup['receipt']>,
  exp: { operation: string; resultKind: 'session' | 'task'; commandId: string },
): boolean {
  if (r.command_id !== exp.commandId || r.operation !== exp.operation || r.result_kind !== exp.resultKind || !r.result_id) return false
  if (r.session_id !== null && r.session_id !== op.parentSessionId) return false
  if (exp.operation === 'session_archive' || exp.operation === 'session_unarchive') return r.result_id === op.parentSessionId
  if (exp.operation === 'task_cancel' && op.cancelTaskId) return r.result_id === op.cancelTaskId
  return true
}

const WORKSPACE_OP_TO_RECEIPT: Record<PendingWorkspaceOpKind, string> = {
  register_open: 'workspace_register',
  register_create: 'workspace_register',
  relink: 'workspace_relink',
  remove: 'workspace_remove',
}

/**
 * Durable-within-tab ledger for in-flight fork, edit-fork, lifecycle, and
 * workspace management commands. Stores strictly non-sensitive metadata in
 * SafeStorage('session') and keeps transient text/path payloads in volatile RAM.
 */
export class PendingOperationsStore {
  private readonly storage: SafeStorage
  private readonly now: () => string
  private readonly businessOps = new Map<string, PendingBusinessOperation>()
  private readonly workspaceOps = new Map<string, PendingWorkspaceOperation>()
  /** Volatile RAM-only transient payloads (never serialized to SafeStorage). */
  private readonly transientBusinessPayloads = new Map<string, Record<string, unknown>>()
  private readonly transientWorkspacePayloads = new Map<string, Record<string, unknown>>()
  private readonly listeners = new Set<() => void>()
  private revision = 0
  private lastStorageStatus: StorageStatus
  private cachedSnapshot: PendingOperationsSnapshot

  constructor(options: PendingOperationsStoreOptions = {}) {
    this.storage = options.storage ?? createBrowserSafeStorage('session')
    this.now = options.now ?? (() => new Date().toISOString())
    for (const op of readPersistedList(
      this.storage,
      PENDING_BUSINESS_OPS_STORAGE_KEY,
      sanitizeBusinessOperation,
    )) {
      this.businessOps.set(businessOperationKey(op), op)
    }
    for (const op of readPersistedList(
      this.storage,
      PENDING_WORKSPACE_OPS_STORAGE_KEY,
      sanitizeWorkspaceOperation,
    )) {
      this.workspaceOps.set(workspaceOperationKey(op), op)
    }
    this.lastStorageStatus = this.storage.getStatus()
    this.cachedSnapshot = this.refreshSnapshot(this.lastStorageStatus)
    this.storage.subscribe(() => {
      const nextStatus = this.storage.getStatus()
      if (nextStatus !== this.lastStorageStatus) {
        this.lastStorageStatus = nextStatus
        this.emit()
      }
    })
  }

  get storageStatus(): StorageStatus {
    return this.storage.getStatus()
  }

  get storageDegraded(): boolean {
    return !this.storage.getStatus().persistent
  }

  get storageRiskNotice(): string | null {
    return formatStorageRiskNotice(this.storage.getStatus())
  }

  private refreshSnapshot(status = this.storage.getStatus()): PendingOperationsSnapshot {
    this.lastStorageStatus = status
    this.revision += 1
    this.cachedSnapshot = {
      revision: this.revision,
      businessOps: [...this.businessOps.values()],
      workspaceOps: [...this.workspaceOps.values()],
      storageStatus: status,
      storageDegraded: !status.persistent,
      storageRiskNotice: formatStorageRiskNotice(status),
    }
    return this.cachedSnapshot
  }

  getSnapshot = (): PendingOperationsSnapshot => {
    const status = this.storage.getStatus()
    return status !== this.lastStorageStatus ? this.refreshSnapshot(status) : this.cachedSnapshot
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  private emit(): void {
    this.refreshSnapshot()
    for (const listener of this.listeners) listener()
  }

  private flush(kind: 'biz' | 'ws'): void {
    this.storage.setItem(
      kind === 'biz' ? PENDING_BUSINESS_OPS_STORAGE_KEY : PENDING_WORKSPACE_OPS_STORAGE_KEY,
      JSON.stringify([...(kind === 'biz' ? this.businessOps : this.workspaceOps).values()]),
    )
    this.emit()
  }

  private commitBusinessOp(
    key: string,
    op: PendingBusinessOperation,
    transientPayload?: Record<string, unknown>,
  ): PendingBusinessOperation {
    this.businessOps.set(key, op)
    if (transientPayload !== undefined) this.transientBusinessPayloads.set(key, { ...transientPayload })
    this.flush('biz')
    return op
  }

  // Business operations -----------------------------------------------------

  recordBusinessOp(
    input: RecordPendingBusinessOpInput,
    transientPayload?: Record<string, unknown>,
  ): PendingBusinessOperation {
    const t = this.now()
    const candidate = sanitizeBusinessOperation({ ...input, phase: input.phase ?? 'submitted', createdAt: input.createdAt ?? t, updatedAt: input.updatedAt ?? t })
    if (!candidate) throw new Error('Invalid business op')
    return this.commitBusinessOp(businessOperationKey(candidate), candidate, transientPayload)
  }

  updateBusinessOp(
    identity: PendingBusinessOpKeyParts | string,
    patch: Partial<
      Omit<
        PendingBusinessOperation,
        'coreInstanceId' | 'workspaceId' | 'parentSessionId' | 'opKind' | 'targetBoundaryKey'
      >
    >,
    transientPayload?: Record<string, unknown>,
  ): PendingBusinessOperation | null {
    const key = typeof identity === 'string' ? identity : businessOperationKey(identity)
    const existing = this.businessOps.get(key)
    if (!existing) return null
    const updated = sanitizeBusinessOperation({
      ...existing,
      ...patch,
      coreInstanceId: existing.coreInstanceId,
      workspaceId: existing.workspaceId,
      parentSessionId: existing.parentSessionId,
      opKind: existing.opKind,
      targetBoundaryKey: existing.targetBoundaryKey,
      createdAt: existing.createdAt,
      updatedAt: patch.updatedAt ?? this.now(),
    })
    return updated ? this.commitBusinessOp(key, updated, transientPayload) : null
  }

  clearBusinessOp(identity: PendingBusinessOpKeyParts | string): boolean {
    const key = typeof identity === 'string' ? identity : businessOperationKey(identity)
    const existed = this.businessOps.delete(key)
    this.transientBusinessPayloads.delete(key)
    if (!existed) return false
    this.flush('biz')
    return true
  }

  private opKey(identity: PendingBusinessOpKeyParts | string): string {
    return typeof identity === 'string' ? identity : businessOperationKey(identity)
  }

  getBusinessOp(identity: PendingBusinessOpKeyParts | string): PendingBusinessOperation | undefined {
    return this.businessOps.get(this.opKey(identity))
  }

  findPendingBusinessOps(filter: PendingBusinessOpFilter = {}): PendingBusinessOperation[] {
    const phases = filter.phases ? new Set(filter.phases) : null
    return [...this.businessOps.values()].filter(
      op =>
        (filter.includeCompleted === true || phases !== null || op.phase !== 'completed') &&
        (!phases || phases.has(op.phase)) &&
        (filter.coreInstanceId === undefined || op.coreInstanceId === filter.coreInstanceId) &&
        (filter.workspaceId === undefined || op.workspaceId === filter.workspaceId) &&
        (filter.parentSessionId === undefined || op.parentSessionId === filter.parentSessionId) &&
        (filter.opKind === undefined || op.opKind === filter.opKind),
    )
  }

  getTransientBusinessPayload(identity: PendingBusinessOpKeyParts | string): Record<string, unknown> | undefined {
    return this.transientBusinessPayloads.get(this.opKey(identity))
  }

  setTransientBusinessPayload(identity: PendingBusinessOpKeyParts | string, payload: Record<string, unknown> | null): void {
    const key = this.opKey(identity)
    if (payload === null) this.transientBusinessPayloads.delete(key)
    else this.transientBusinessPayloads.set(key, { ...payload })
  }

  markAttachmentCloneCompleted(
    identity: PendingBusinessOpKeyParts | string,
    attachmentId: string,
    clonedAttachmentId?: string,
  ): PendingBusinessOperation | null {
    const key = this.opKey(identity)
    const existing = this.businessOps.get(key)
    if (!existing?.attachments) return null
    let matched = false
    const attachments = existing.attachments.map(item =>
      item.attachmentId !== attachmentId
        ? item
        : ((matched = true), { ...item, completed: true, ...(clonedAttachmentId !== undefined ? { clonedAttachmentId } : {}) }),
    )
    return matched ? this.updateBusinessOp(key, { attachments }) : null
  }

  pendingAttachmentClones(op: PendingBusinessOperation): PendingAttachmentClone[] {
    return (op.attachments ?? []).filter((item) => !item.completed)
  }

  allAttachmentsCloned(op: PendingBusinessOperation): boolean {
    return (op.attachments ?? []).every((item) => item.completed)
  }

  canAutoSendEditFork(op: PendingBusinessOperation): boolean {
    return op.opKind === 'edit_fork' && op.phase === 'completed' && this.allAttachmentsCloned(op)
  }

  /**
   * Stop auto-continuing older operations when the user changes target
   * boundary, session, or workspace. Unconfirmed `submitted` records are
   * cleared; partially completed records move to `needs_confirm` so evidence
   * like `resultSessionId` or `archivePrecondition` is never silently lost.
   */
  supersedeOtherTargets(scope: {
    coreInstanceId?: string
    workspaceId?: string
    parentSessionId?: string
    opKind?: PendingBusinessOpKind
    keepTargetBoundaryKey?: string
    keepWorkspaceId?: string
    keepParentSessionId?: string
  }): PendingBusinessOperation[] {
    const affected: PendingBusinessOperation[] = []
    let changed = false
    for (const [key, op] of [...this.businessOps.entries()]) {
      if (
        op.phase === 'completed' ||
        (scope.coreInstanceId !== undefined && op.coreInstanceId !== scope.coreInstanceId) ||
        (scope.workspaceId !== undefined && op.workspaceId !== scope.workspaceId) ||
        (scope.parentSessionId !== undefined && op.parentSessionId !== scope.parentSessionId) ||
        (scope.opKind !== undefined && op.opKind !== scope.opKind)
      ) continue

      const keepAny = scope.keepWorkspaceId !== undefined || scope.keepParentSessionId !== undefined || scope.keepTargetBoundaryKey !== undefined
      if (
        keepAny &&
        (scope.keepWorkspaceId === undefined || op.workspaceId === scope.keepWorkspaceId) &&
        (scope.keepParentSessionId === undefined || op.parentSessionId === scope.keepParentSessionId) &&
        (scope.keepTargetBoundaryKey === undefined || op.targetBoundaryKey === scope.keepTargetBoundaryKey)
      ) continue

      this.transientBusinessPayloads.delete(key)
      if (op.phase === 'submitted') {
        this.businessOps.delete(key)
        affected.push(op)
        changed = true
      } else if (op.phase !== 'needs_confirm') {
        const updated: PendingBusinessOperation = { ...op, phase: 'needs_confirm', updatedAt: this.now() }
        this.businessOps.set(key, updated)
        affected.push(updated)
        changed = true
      }
    }
    if (changed) this.flush('biz')
    return affected
  }

  async reconcileBusinessReceipt(
    client: Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>,
    op: PendingBusinessOperation,
    currentCoreInstanceId: string,
    options: { target?: BusinessReconcileTarget } = {},
  ): Promise<BusinessReconcileResult> {
    const target: BusinessReconcileTarget =
      options.target ??
      (op.opKind === 'archive' && op.phase === 'task_cancelled_archive_pending'
        ? 'archive'
        : op.opKind === 'archive' && op.cancelCommandId && !op.archivePrecondition
          ? 'cancel'
          : 'primary')
    const expected = expectedOperationForReceipt(op, target)
    const lookup = await client.commandReceipt(op.workspaceId, expected.commandId)
    const sameInstance = op.coreInstanceId === currentCoreInstanceId

    if (!lookup.found || !lookup.receipt) {
      return sameInstance
        ? { status: 'unconfirmed_same_instance', canRetrySameCommand: true, op }
        : { status: 'instance_changed_unverified', canRetrySameCommand: false, receipt: null, op }
    }

    const receipt = lookup.receipt
    if (!receiptMatchesBusinessOp(op, receipt, expected)) {
      return { status: 'receipt_mismatch', canRetrySameCommand: false, receipt, op }
    }

    if (!sameInstance) {
      try {
        const wsList = await client.workspaces()
        if (!wsList.items.some(item => item.workspace_id === op.workspaceId && !item.removed)) throw 0
        await client.chatSession(op.workspaceId, op.parentSessionId)
        if ((op.opKind === 'fork' || op.opKind === 'edit_fork') && receipt.result_id) {
          await client.chatSession(op.workspaceId, receipt.result_id)
        }
      } catch {
        return { status: 'instance_changed_unverified', canRetrySameCommand: false, receipt, op }
      }
    }

    const nextPhase: PendingBusinessOpPhase =
      op.opKind === 'fork' || op.opKind === 'unarchive' || (op.opKind === 'archive' && target !== 'cancel')
        ? 'completed'
        : op.opKind === 'edit_fork' && op.phase !== 'completed'
          ? 'forked_pending_hydrate'
          : op.phase
    const patch = { phase: nextPhase, ...(expected.resultKind === 'session' && receipt.result_id ? { resultSessionId: receipt.result_id } : {}) }
    const updated = this.updateBusinessOp(op, patch) ?? { ...op, ...patch }
    return { status: 'confirmed', receipt, resultSessionId: receipt.result_id, op: updated }
  }

  // Workspace management operations -----------------------------------------

  recordWorkspaceOp(
    input: RecordPendingWorkspaceOpInput,
    transientLookupPayload?: Record<string, unknown>,
  ): PendingWorkspaceOperation {
    const candidate = sanitizeWorkspaceOperation({ ...input, createdAt: input.createdAt ?? this.now() })
    if (!candidate) throw new Error('Invalid workspace op')
    const key = workspaceOperationKey(candidate)
    this.workspaceOps.set(key, candidate)
    if (transientLookupPayload !== undefined) this.transientWorkspacePayloads.set(key, { ...transientLookupPayload })
    this.flush('ws')
    return candidate
  }

  clearWorkspaceOp(identity: PendingWorkspaceOpKeyParts | string): boolean {
    const key = typeof identity === 'string' ? identity : workspaceOperationKey(identity)
    const existed = this.workspaceOps.delete(key)
    this.transientWorkspacePayloads.delete(key)
    if (!existed) return false
    this.flush('ws')
    return true
  }

  listWorkspaceManagementOps(coreInstanceId?: string): PendingWorkspaceOperation[] {
    const items = [...this.workspaceOps.values()]
    return coreInstanceId === undefined
      ? items
      : items.filter((op) => op.coreInstanceId === coreInstanceId)
  }

  getTransientWorkspacePayload(
    identity: PendingWorkspaceOpKeyParts | string,
  ): Record<string, unknown> | undefined {
    const key = typeof identity === 'string' ? identity : workspaceOperationKey(identity)
    return this.transientWorkspacePayloads.get(key)
  }

  async reconcileWorkspaceOp(
    client: Pick<ApiClient, 'workspaceCommandReceipt' | 'workspaces'>,
    op: PendingWorkspaceOperation,
    currentCoreInstanceId: string,
    overridePayload?: Record<string, unknown>,
  ): Promise<WorkspaceReconcileResult> {
    const payload = overridePayload ?? this.getTransientWorkspacePayload(op)
    const sameInst = op.coreInstanceId === currentCoreInstanceId
    if (!sameInst || !payload) {
      return {
        status: sameInst ? 'needs_path_reselection' : 'instance_changed_reconcile_list',
        workspaces: await client.workspaces(),
        hasExactParams: false,
        op,
      }
    }
    const lookup = await client.workspaceCommandReceipt({
      receipt_owner_id: op.receiptOwnerId,
      command_id: op.commandId,
      operation: WORKSPACE_OP_TO_RECEIPT[op.operation],
      ...(op.workspaceId ? { workspace_id: op.workspaceId } : {}),
      payload,
    })
    if (lookup.found && !lookup.matched && lookup.receipt) {
      return { status: 'mismatched', receipt: lookup.receipt, op }
    }
    const workspaces = await client.workspaces()
    if (!lookup.found || !lookup.receipt) {
      return { status: 'unconfirmed_same_instance', workspaces, hasExactParams: true, op }
    }
    const targetId = lookup.receipt.result_id ?? op.workspaceId ?? null
    return {
      status: 'confirmed',
      receipt: lookup.receipt,
      workspace: (targetId ? workspaces.items.find(item => item.workspace_id === targetId) : undefined) ?? null,
      workspaces,
      op,
    }
  }
}

export function createPendingOperationsStore(
  options: PendingOperationsStoreOptions = {},
): PendingOperationsStore {
  return new PendingOperationsStore(options)
}
