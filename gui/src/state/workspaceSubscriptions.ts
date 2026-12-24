import { ApiError } from '../api/client'

export const SUBSCRIPTION_BUSY_MESSAGE = '订阅仍未释放，请检查其他标签页或稍后重试'

const MAX_SUBSCRIPTION_BUSY_RETRIES = 3
const DEFAULT_PAUSE_TIMEOUT_MS = 500
const SUBSCRIPTION_BUSY_REASONS = new Set(['chat_subscription', 'event_subscription'])

export interface CloseableSocket {
  onopen?: (() => void) | null
  onmessage?: ((event: { data: string }) => void) | null
  onclose: (() => void) | null
  readyState?: number
  addEventListener?: (type: 'close', listener: () => void) => void
  removeEventListener?: (type: 'close', listener: () => void) => void
  close(): void
}

/**
 * Detach in-flight socket callbacks and close the socket, waiting up to
 * `timeoutMs` for close completion when the socket has an active numeric
 * `readyState !== 3`.
 */
export async function closeSocketBounded(
  socket: CloseableSocket | null,
  timeoutMs = DEFAULT_PAUSE_TIMEOUT_MS,
): Promise<{ timedOut: boolean }> {
  if (!socket) return { timedOut: false }
  socket.onopen = null
  socket.onmessage = null
  if (typeof socket.readyState !== 'number' || socket.readyState === 3) {
    socket.onclose = null
    try {
      socket.close()
    } catch {
      // A half-open socket may throw on close; ignore.
    }
    return { timedOut: false }
  }
  return new Promise<{ timedOut: boolean }>((resolve) => {
    let settled = false
    let timer: ReturnType<typeof setTimeout> | null = null
    const cleanup = () => {
      if (timer !== null) {
        clearTimeout(timer)
        timer = null
      }
      if (socket.onclose === onClose) socket.onclose = null
      socket.removeEventListener?.('close', onClose)
    }
    const finish = (timedOut: boolean) => {
      if (settled) return
      settled = true
      cleanup()
      resolve({ timedOut })
    }
    const onClose = () => finish(false)
    socket.onclose = onClose
    socket.addEventListener?.('close', onClose)
    timer = setTimeout(() => finish(true), Math.max(0, timeoutMs))
    try {
      socket.close()
    } catch {
      finish(false)
    }
  })
}

export interface ManagedSubscriptionStore {
  pauseForManagement(timeoutMs?: number): Promise<{ timedOut: boolean }>
  resumeAfterManagement(): void
}

export type ReconcileOutcome<T = unknown> =
  | { kind: 'unchanged'; instanceId?: string | null; error?: unknown }
  | { kind: 'rebound'; instanceId?: string | null; value?: T }
  | { kind: 'removed'; instanceId?: string | null; value?: T }
  | { kind: 'failed'; error?: unknown }

export type WithReleasedResult<T> =
  | { status: 'cancelled' }
  | { status: 'succeeded'; value: T }
  | { status: 'subscription_busy'; message: string; error: ApiError }
  | {
      status: 'aborted_timeout'
      outcome: ReconcileOutcome<T>
      frozen: boolean
      retryReconcile?: () => Promise<WithReleasedResult<T>>
    }
  | {
      status: 'reconciled'
      error: unknown
      outcome: ReconcileOutcome<T>
      frozen: boolean
      retryReconcile?: () => Promise<WithReleasedResult<T>>
    }

export interface WithReleasedOptions<T> {
  targetWorkspaceId: string
  activeWorkspaceId: string | null
  instanceId: string | null
  runLeaveGuards?: () => Promise<boolean> | boolean
  submit: () => Promise<T>
  reconcile: () => Promise<ReconcileOutcome<T>>
  onRetryHint?: (msg: string) => void
  pauseTimeoutMs?: number
  shouldResumeOnSuccess?: (value: T) => boolean
}

export interface WorkspaceSubscriptionCoordinatorOptions {
  retryYield?: () => Promise<void>
  defaultPauseTimeoutMs?: number
}

function busyReasonCode(reason: unknown): string | null {
  if (typeof reason === 'string') return reason
  if (
    reason !== null &&
    typeof reason === 'object' &&
    typeof (reason as { code?: unknown }).code === 'string'
  ) {
    return (reason as { code: string }).code
  }
  return null
}

/** True only for 503 `busy` errors caused exclusively by WS subscriptions. */
export function isSubscriptionOnlyBusy(error: unknown): error is ApiError {
  if (!(error instanceof ApiError) || error.status !== 503 || error.code !== 'busy') return false
  const reasons = error.details?.reasons
  if (!Array.isArray(reasons) || reasons.length === 0) return false
  return reasons.every((reason) => {
    const code = busyReasonCode(reason)
    return code !== null && SUBSCRIPTION_BUSY_REASONS.has(code)
  })
}

const defaultRetryYield = (): Promise<void> => Promise.resolve()

/**
 * Coordinates WebSocket subscription release, send freezing, bounded retry,
 * and authoritative reconciliation across SyncStore, ChatStore, and
 * ActivityStore for workspace management mutations.
 */
export class WorkspaceSubscriptionCoordinator {
  private readonly syncStores = new Map<string, Set<ManagedSubscriptionStore>>()
  private readonly chatStores = new Map<string, Set<ManagedSubscriptionStore>>()
  private readonly activityStores = new Map<string, Set<ManagedSubscriptionStore>>()
  private readonly frozenWorkspaces = new Set<string>()
  private readonly freezeListeners = new Set<() => void>()
  private readonly activeOpByWorkspace = new Map<string, number>()

  private activeWorkspaceId: string | null = null
  private workspaceEpoch = 0
  private resetEpoch = 0
  private nextOpToken = 0
  private readonly retryYield: () => Promise<void>
  private readonly defaultPauseTimeoutMs: number

  constructor(options: WorkspaceSubscriptionCoordinatorOptions = {}) {
    this.retryYield = options.retryYield ?? defaultRetryYield
    this.defaultPauseTimeoutMs = options.defaultPauseTimeoutMs ?? DEFAULT_PAUSE_TIMEOUT_MS
  }

  registerSync(workspaceId: string, store: ManagedSubscriptionStore): () => void {
    return this.registerStore(this.syncStores, workspaceId, store)
  }

  registerChat(workspaceId: string, store: ManagedSubscriptionStore): () => void {
    return this.registerStore(this.chatStores, workspaceId, store)
  }

  registerActivity(workspaceId: string, store: ManagedSubscriptionStore): () => void {
    return this.registerStore(this.activityStores, workspaceId, store)
  }

  isSendFrozen = (workspaceId: string): boolean => this.frozenWorkspaces.has(workspaceId)

  subscribeFreeze = (listener: () => void): (() => void) => {
    this.freezeListeners.add(listener)
    return () => {
      this.freezeListeners.delete(listener)
    }
  }

  setActiveWorkspace(workspaceId: string | null): void {
    if (workspaceId === this.activeWorkspaceId) return
    this.activeWorkspaceId = workspaceId
    this.workspaceEpoch += 1
    let unfrozen = false
    for (const wid of [...this.frozenWorkspaces]) {
      if (wid !== workspaceId) {
        this.frozenWorkspaces.delete(wid)
        unfrozen = true
      }
    }
    if (unfrozen) this.notifyFreeze()
  }

  reset(): void {
    this.resetEpoch += 1
    this.workspaceEpoch += 1
    this.activeOpByWorkspace.clear()
    this.activeWorkspaceId = null
    if (this.frozenWorkspaces.size > 0) {
      this.frozenWorkspaces.clear()
      this.notifyFreeze()
    }
  }

  async withReleasedSubscriptions<T>(
    options: WithReleasedOptions<T>,
  ): Promise<WithReleasedResult<T>> {
    const {
      targetWorkspaceId,
      activeWorkspaceId,
      instanceId,
      runLeaveGuards,
      submit,
      reconcile,
      onRetryHint,
      pauseTimeoutMs = this.defaultPauseTimeoutMs,
      shouldResumeOnSuccess,
    } = options

    this.setActiveWorkspace(activeWorkspaceId)

    const isManagingActive = targetWorkspaceId === activeWorkspaceId
    const startResetEpoch = this.resetEpoch
    const startWorkspaceEpoch = this.workspaceEpoch
    const opToken = ++this.nextOpToken
    this.activeOpByWorkspace.set(targetWorkspaceId, opToken)

    const isCurrent = () => {
      if (startResetEpoch !== this.resetEpoch) return false
      if (this.activeOpByWorkspace.get(targetWorkspaceId) !== opToken) return false
      if (isManagingActive && startWorkspaceEpoch !== this.workspaceEpoch) return false
      return true
    }

    if (!isManagingActive) {
      try {
        const value = await submit()
        return { status: 'succeeded', value }
      } catch (error) {
        return this.runReconcile(
          { targetWorkspaceId, instanceId, reconcile, isManagingActive: false, isCurrent },
          error,
          'reconciled',
        )
      }
    }

    if (runLeaveGuards) {
      const allowed = await runLeaveGuards()
      if (!allowed || !isCurrent()) {
        return { status: 'cancelled' }
      }
    }

    this.freeze(targetWorkspaceId)

    const mounted = this.storesFor(targetWorkspaceId)
    const pauseResults = await Promise.all(
      mounted.map((store) => store.pauseForManagement(pauseTimeoutMs)),
    )

    if (!isCurrent()) {
      return { status: 'cancelled' }
    }

    if (pauseResults.some((result) => result.timedOut)) {
      return this.runReconcile(
        {
          targetWorkspaceId,
          instanceId,
          reconcile,
          isManagingActive: true,
          isCurrent,
        },
        new Error('subscription_close_timeout'),
        'aborted_timeout',
      )
    }

    let lastError: unknown
    for (let attempt = 0; attempt <= MAX_SUBSCRIPTION_BUSY_RETRIES; attempt += 1) {
      try {
        const value = await submit()
        if (isCurrent()) {
          if (shouldResumeOnSuccess?.(value)) {
            this.resumeMountedStores(targetWorkspaceId)
          }
          this.unfreeze(targetWorkspaceId)
        }
        return { status: 'succeeded', value }
      } catch (error) {
        lastError = error
        if (!isCurrent()) {
          return { status: 'cancelled' }
        }
        if (isSubscriptionOnlyBusy(error)) {
          if (attempt < MAX_SUBSCRIPTION_BUSY_RETRIES) {
            await this.retryYield()
            if (!isCurrent()) {
              return { status: 'cancelled' }
            }
            continue
          }
          onRetryHint?.(SUBSCRIPTION_BUSY_MESSAGE)
          this.resumeMountedStores(targetWorkspaceId)
          this.unfreeze(targetWorkspaceId)
          return {
            status: 'subscription_busy',
            message: SUBSCRIPTION_BUSY_MESSAGE,
            error,
          }
        }
        break
      }
    }

    return this.runReconcile(
      {
        targetWorkspaceId,
        instanceId,
        reconcile,
        isManagingActive: true,
        isCurrent,
      },
      lastError,
      'reconciled',
    )
  }

  private async runReconcile<T>(
    ctx: {
      targetWorkspaceId: string
      instanceId: string | null
      reconcile: () => Promise<ReconcileOutcome<T>>
      isManagingActive: boolean
      isCurrent: () => boolean
    },
    error: unknown,
    resultStatus: 'aborted_timeout' | 'reconciled',
  ): Promise<WithReleasedResult<T>> {
    let outcome: ReconcileOutcome<T>
    try {
      outcome = await ctx.reconcile()
    } catch (reconcileError) {
      outcome = { kind: 'failed', error: reconcileError }
    }

    if (!ctx.isCurrent()) {
      return resultStatus === 'aborted_timeout'
        ? { status: 'aborted_timeout', outcome, frozen: false }
        : { status: 'reconciled', error, outcome, frozen: false }
    }

    if (outcome.kind === 'failed') {
      const retryReconcile = () => this.runReconcile(ctx, error, resultStatus)
      const frozen = ctx.isManagingActive
      return resultStatus === 'aborted_timeout'
        ? { status: 'aborted_timeout', outcome, frozen, retryReconcile }
        : { status: 'reconciled', error, outcome, frozen, retryReconcile }
    }

    if (ctx.isManagingActive) {
      const sameInstance = outcome.instanceId === undefined || outcome.instanceId === ctx.instanceId
      if (outcome.kind === 'unchanged' && sameInstance) {
        this.resumeMountedStores(ctx.targetWorkspaceId)
      }
      this.unfreeze(ctx.targetWorkspaceId)
    }

    return resultStatus === 'aborted_timeout'
      ? { status: 'aborted_timeout', outcome, frozen: false }
      : { status: 'reconciled', error, outcome, frozen: false }
  }

  private registerStore(
    bucket: Map<string, Set<ManagedSubscriptionStore>>,
    workspaceId: string,
    store: ManagedSubscriptionStore,
  ): () => void {
    let set = bucket.get(workspaceId)
    if (!set) {
      set = new Set()
      bucket.set(workspaceId, set)
    }
    set.add(store)
    if (this.frozenWorkspaces.has(workspaceId)) {
      void store.pauseForManagement(0)
    }
    return () => {
      const current = bucket.get(workspaceId)
      if (!current) return
      current.delete(store)
      if (current.size === 0) bucket.delete(workspaceId)
    }
  }

  private storesFor(workspaceId: string): ManagedSubscriptionStore[] {
    return [
      ...(this.syncStores.get(workspaceId) ?? []),
      ...(this.chatStores.get(workspaceId) ?? []),
      ...(this.activityStores.get(workspaceId) ?? []),
    ]
  }

  private resumeMountedStores(workspaceId: string): void {
    for (const store of this.storesFor(workspaceId)) {
      store.resumeAfterManagement()
    }
  }

  private freeze(workspaceId: string): void {
    if (this.frozenWorkspaces.has(workspaceId)) return
    this.frozenWorkspaces.add(workspaceId)
    this.notifyFreeze()
  }

  private unfreeze(workspaceId: string): void {
    if (!this.frozenWorkspaces.delete(workspaceId)) return
    this.notifyFreeze()
  }

  private notifyFreeze(): void {
    for (const listener of [...this.freezeListeners]) listener()
  }
}
