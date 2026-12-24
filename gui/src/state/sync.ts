/**
 * Snapshot + event-stream sync engine, mirroring the reference consumer in
 * `tests/fixtures/core_api_client.py`:
 *
 * - boot anchors one consistent `GET /v1/snapshot` cursor, then opens the
 *   WebSocket hint stream at `/v1/events/stream` (with an optional auth token);
 * - WS `hello`/`cursor`/`ping` messages carry no facts — a `latest_cursor`
 *   ahead of ours only schedules a durable pull;
 * - pulls page `GET /v1/events?after=<cursor>&limit=100` until `has_more` is
 *   false, commit each page after its dependent reads, dedupe by `event_id`, and skip
 *   events at or below the anchor (a page whose first event is ahead of
 *   `cursor + 1` is fine — pages are authoritative);
 * - a stream or required projection failure moves to `reconnecting` with capped exponential
 *   backoff, and a successful reconnect runs a full resync (fresh snapshot +
 *   remainder pull) rather than trusting the old maps; after
 *   `maxReconnectAttempts` failures the store goes `offline` until
 *   `retry()` is called. A typed `401/unauthorized` is permanent for the
 *   current page token, so it enters `unauthorized` immediately without
 *   backoff.
 *
 * The store is framework-agnostic: plain class, `subscribe`/`getState`
 * shaped for a later `useSyncExternalStore` binding. Timers and the WebSocket
 * factory are injected, so tests never touch wall-clock or real sockets.
 *
 * Created-event payloads are deliberately partial on the wire
 * (`session.created` carries only `{lifecycle, health}`, `task.created` only
 * `{status, row_version}`, `workflow_run.created` only lineage facts), so the
 * store fetches their detail and stages changes in event order.
 */
import { ApiError, type ApiClient } from '../api/client'
import { closeSocketBounded } from './workspaceSubscriptions'
import type {
  ApprovalWire,
  EventWire,
  RunViewWire,
  SessionWire,
  StreamHintWire,
  TaskRunWire,
  WorkflowRunWire,
  WorkflowStatus,
} from '../api/types'

export type ConnectionState = 'connecting' | 'live' | 'reconnecting' | 'offline' | 'unauthorized'

export interface WorkflowRunProjection {
  run: WorkflowRunWire
  /** Full run view, loaded on `workflow_run.created` or on-demand refetch. */
  view: RunViewWire | null
  nodeEventSeq: number
}

export interface SyncState {
  connection: ConnectionState
  cursor: number
  capabilitiesRevision: number
  sessions: Map<string, SessionWire>
  tasks: Map<string, TaskRunWire>
  workflowRuns: Map<string, WorkflowRunProjection>
  pendingApprovals: Map<string, ApprovalWire>
  approvalsChecking: boolean
  approvalsError: string | null
  lastEventAt: string | null
}

/** Minimal structural slice of the DOM WebSocket the store relies on. */
export interface WebSocketLike {
  onopen?: (() => void) | null
  onmessage: ((event: { data: string }) => void) | null
  onclose: (() => void) | null
  readyState?: number
  addEventListener?: (type: 'close', listener: () => void) => void
  removeEventListener?: (type: 'close', listener: () => void) => void
  close(): void
}

export type WebSocketFactory = (url: string) => WebSocketLike
export type Sleep = (ms: number) => Promise<void>

export interface SyncStoreOptions {
  client: ApiClient
  token: string
  wsFactory?: WebSocketFactory
  sleep?: Sleep
  maxReconnectAttempts?: number
  backoffMs?: (attempt: number) => number
  refreshDirectory?: (initial: boolean) => Promise<void>
}

type EventChanges = Pick<SyncState, 'sessions' | 'tasks' | 'workflowRuns'>
type ApprovalSettlement = { generation: number; ticket: number } & (
  | { ok: true; approvals: Map<string, ApprovalWire> }
  | { ok: false; error: unknown }
)
type ApprovalRefresh = { generation: number; result: Promise<void> }
const directoryEvent = /^(session|task|turn|agent_run|approval|workflow_run|workflow_node|recovery)\.|^grant\.revoked$/
const approvalEvent = /^(approval|workflow_run|workflow_node|turn|agent_run|task|recovery)\.|^(grant\.revoked|session\.archived)$/

const DEFAULT_MAX_RECONNECT_ATTEMPTS = 5
const MAX_BACKOFF_MS = 15_000

export function defaultBackoffMs(attempt: number): number {
  return Math.min(1000 * 2 ** (attempt - 1), MAX_BACKOFF_MS)
}

const defaultSleep: Sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

// The DOM WebSocket's `onmessage` is contravariantly incompatible with the
// store's minimal handler type; the structural slice is all the store needs.
const defaultWsFactory: WebSocketFactory = (url) => new WebSocket(url) as WebSocketLike

export class SyncStore {
  private state: SyncState = {
    connection: 'connecting',
    cursor: 0,
    capabilitiesRevision: 0,
    sessions: new Map(),
    tasks: new Map(),
    workflowRuns: new Map(),
    pendingApprovals: new Map(),
    approvalsChecking: false,
    approvalsError: null,
    lastEventAt: null,
  }

  private readonly client: ApiClient
  private readonly token: string
  private readonly refreshDirectory?: (initial: boolean) => Promise<void>
  private readonly wsFactory: WebSocketFactory
  private readonly sleep: Sleep
  private readonly maxReconnectAttempts: number
  private readonly backoffMs: (attempt: number) => number

  private readonly listeners = new Set<() => void>()
  private readonly seenEventIds = new Set<string>()
  private pullChain: Promise<void> = Promise.resolve()
  private ws: WebSocketLike | null = null
  private attempts = 0
  private approvalRefresh?: ApprovalRefresh
  private lastApprovalSettlement: ApprovalSettlement | null = null
  private approvalBlockedCursor: number | null = null
  private approvalsTicket = 0
  private generation = 0
  private started = false
  private stopped = false
  private recovering = false
  private pausedForManagement = false
  private wasActiveBeforePause = false

  constructor(options: SyncStoreOptions) {
    this.client = options.client
    this.token = options.token
    this.refreshDirectory = options.refreshDirectory
    this.wsFactory = options.wsFactory ?? defaultWsFactory
    this.sleep = options.sleep ?? defaultSleep
    this.maxReconnectAttempts = options.maxReconnectAttempts ?? DEFAULT_MAX_RECONNECT_ATTEMPTS
    this.backoffMs = options.backoffMs ?? defaultBackoffMs
  }

  getState = (): SyncState => this.state

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => this.listeners.delete(listener)
  }


  rememberTask(task: TaskRunWire): void {
    const tasks = mergeVersioned(this.state.tasks, [[task.task_run_id, task]])
    if (tasks !== this.state.tasks) this.patch({tasks})
  }

  rememberRunSummaries(runs: readonly WorkflowRunWire[]): void {
    const workflowRuns = new Map(this.state.workflowRuns)
    let changed = false
    for (const run of runs) {
      const known = workflowRuns.get(run.workflow_run_id)
      if (known && known.run.row_version >= run.row_version) continue
      workflowRuns.set(run.workflow_run_id, known
        ? withRun(known, run) : {run, view:null, nodeEventSeq:0})
      changed = true
    }
    if (changed) this.patch({workflowRuns})
  }

  /** Boot: snapshot → replace maps, anchor the cursor, open the hint stream. */
  async start(): Promise<void> {
    if (this.pausedForManagement) {
      this.stopped = false
      this.wasActiveBeforePause = true
      return
    }
    if (this.started) return
    this.started = true
    this.stopped = false
    const generation = ++this.generation
    this.recovering = false
    this.attempts = 0
    this.pullChain = Promise.resolve()
    this.seenEventIds.clear()
    this.patch({ connection: 'connecting', approvalsError: null })
    try {
      await this.loadSnapshot(generation, true)
      if (this.isCurrent(generation)) this.openSocket(generation)
    } catch (error) {
      this.handleSyncFailure(error, generation)
    }
  }

  /** Manual recovery from `offline`; resets the backoff budget. */
  retry(): void {
    if (this.pausedForManagement) {
      this.stopped = false
      this.wasActiveBeforePause = true
      return
    }
    if (this.state.connection !== 'offline') return
    this.attempts = 0
    this.handleSyncFailure()
  }

  stop(): void {
    this.stopped = true
    this.started = false
    this.wasActiveBeforePause = false
    this.generation += 1
    this.resetApprovalReads()
    this.closeSocket()
  }

  pauseForManagement(timeoutMs = 500): Promise<{ timedOut: boolean }> {
    if (!this.pausedForManagement) {
      this.wasActiveBeforePause = this.started && !this.stopped
    }
    this.pausedForManagement = true
    this.started = false
    this.generation += 1
    this.recovering = false
    this.resetApprovalReads()
    const ws = this.ws
    this.ws = null
    return closeSocketBounded(ws, timeoutMs)
  }

  resumeAfterManagement(): void {
    this.pausedForManagement = false
    if (this.wasActiveBeforePause && !this.stopped) {
      this.wasActiveBeforePause = false
      void this.start()
    }
  }

  /** Re-read approvals after a local command settles before its event arrives. */
  async refreshPendingApprovals(invalidate = false): Promise<void> {
    if (this.stopped || this.pausedForManagement || this.state.connection === 'unauthorized') return
    if (this.state.approvalsError && this.approvalBlockedCursor !== null && this.ws && !this.recovering) {
      // Replaying the blocked page renews its projections and approval check.
      // After the replay issues its read, a local invalidation must still renew that read.
      await this.schedulePull(this.approvalBlockedCursor)
      return
    }
    const generation = this.generation
    const pending = this.readApprovals(generation)
    if (invalidate || this.state.approvalsError) this.invalidateApprovals()
    await pending.result
    if (!this.isCurrent(generation)) return
    const settlement = this.lastApprovalSettlement
    if (settlement?.generation !== generation || settlement.ticket !== this.approvalsTicket) return
    if (!settlement.ok) {
      if (isUnauthorized(settlement.error)) this.handleSyncFailure(settlement.error, generation)
      else this.markApprovalCheckFailed()
    } else if (settlement.approvals !== this.state.pendingApprovals || this.state.approvalsChecking) {
      this.patch({pendingApprovals: settlement.approvals, approvalsChecking: false, approvalsError: null})
    }
  }

  // Snapshot / resync ---------------------------------------------------------

  private async loadSnapshot(generation: number, initial = false): Promise<void> {
    const approvalsTicket = this.approvalsTicket
    const snapshot = await this.client.snapshot()
    if (!this.isCurrent(generation)) return
    const workflowRuns = new Map<string, WorkflowRunProjection>()
    for (const run of snapshot.workflow_runs) {
      const previous = this.state.workflowRuns.get(run.workflow_run_id)
      workflowRuns.set(run.workflow_run_id, { run, view: null, nodeEventSeq: previous?.nodeEventSeq ?? 0 })
    }
    const pendingApprovals = new Map<string, ApprovalWire>()
    for (const approval of snapshot.pending_approvals) {
      pendingApprovals.set(approval.approval_id, approval)
    }
    // The snapshot carries no sessions/tasks; repopulate the session index
    // from the list endpoint (first page) and let live events fill the rest.
    const sessions = new Map<string, SessionWire>()
    void this.refreshSidebarDirectory(initial)
    const sessionsPage = await this.client.listSessions({ limit: 100 })
    if (!this.isCurrent(generation)) return
    for (const session of sessionsPage.sessions) {
      sessions.set(session.session_id, session)
    }
    this.seenEventIds.clear()
    this.state = {
      ...this.state,
      cursor: snapshot.cursor,
      capabilitiesRevision: this.state.capabilitiesRevision + 1,
      workflowRuns,
      ...(approvalsTicket === this.approvalsTicket ? {pendingApprovals, approvalsChecking: false, approvalsError: null} : {}),
      sessions,
      tasks: new Map(),
    }
    this.emit()
    // A concurrent read may have finished before the snapshot cursor was sampled.
    if (approvalsTicket !== this.approvalsTicket) await this.refreshPendingApprovals(true)
  }

  private async refreshSidebarDirectory(initial = false): Promise<void> {
    try {
      await this.refreshDirectory?.(initial)
    } catch {
      // SidebarStore reports this failure beside its directory and owns retries.
    }
  }

  /** Gap recovery: fresh snapshot re-anchor, then drain the remainder. */
  private async resync(generation: number): Promise<void> {
    await this.loadSnapshot(generation)
    await this.drainEvents(generation)
  }

  // Event stream ---------------------------------------------------------------

  private wsUrl(): string {
    const query = this.token === '' ? '' : `?token=${encodeURIComponent(this.token)}`
    const path = this.client.scopePath(`/v1/events/stream${query}`)
    if (typeof window !== 'undefined' && window.location) {
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      return `${protocol}//${window.location.host}${path}`
    }
    return path
  }

  private isCurrent(generation: number): boolean {
    return !this.stopped && !this.pausedForManagement && generation === this.generation
  }

  private openSocket(generation: number): void {
    if (!this.isCurrent(generation)) return
    this.closeSocket()
    const ws = this.wsFactory(this.wsUrl())
    this.ws = ws
    ws.onmessage = (event) => {
      if (this.isCurrent(generation)) this.handleHint(event.data)
    }
    ws.onclose = () => {
      if (!this.isCurrent(generation)) return
      this.ws = null
      this.handleSyncFailure(undefined, generation)
    }
  }

  private closeSocket(): void {
    const ws = this.ws
    this.ws = null
    if (ws) {
      ws.onmessage = null
      ws.onclose = null
      try {
        ws.close()
      } catch {
        // A half-open socket may throw on close; the projection is unaffected.
      }
    }
  }

  private handleHint(data: string): void {
    let hint: StreamHintWire
    try {
      hint = JSON.parse(data) as StreamHintWire
    } catch {
      return
    }
    if (!hint || (hint.type !== 'hello' && hint.type !== 'cursor' && hint.type !== 'ping')) return
    if (!Number.isSafeInteger(hint.latest_cursor) || hint.latest_cursor < 0) return
    if (hint.latest_cursor > this.state.cursor) {
      this.schedulePull(hint.latest_cursor)
    } else {
      this.markOnline()
    }
  }

  private markOnline(): void {
    this.attempts = 0
    if (this.state.connection !== 'live') this.patch({ connection: 'live' })
  }

  /** Serialize pulls and skip hints already covered by a previous page. */
  private schedulePull(latestCursor: number): Promise<void> {
    const generation = this.generation
    const socket = this.ws
    this.pullChain = this.pullChain
      .then(async () => {
        if (!this.isCurrent(generation) || this.recovering || latestCursor <= this.state.cursor) return
        await this.drainEvents(generation)
        if (this.isCurrent(generation) && !this.recovering && socket !== null && this.ws === socket) {
          this.markOnline()
        }
      })
      .catch((error: unknown) => this.handleSyncFailure(error, generation))
    return this.pullChain
  }

  private async drainEvents(generation: number): Promise<void> {
    while (this.isCurrent(generation)) {
      const anchor = this.state.cursor
      const page = await this.client.events(anchor)
      if (!this.isCurrent(generation)) return

      const seen = new Set<string>()
      const events: EventWire[] = []
      let last: EventWire | undefined
      for (const event of page.events) {
        if (event.cursor <= anchor || event.cursor === last?.cursor) continue
        if (!Number.isSafeInteger(event.cursor) || (last && event.cursor < last.cursor)) {
          throw new Error('Event page is out of order')
        }
        last = event
        if (seen.has(event.event_id) || this.seenEventIds.has(event.event_id)) continue
        seen.add(event.event_id)
        events.push(event)
      }
      if (!last) {
        if (page.has_more) throw new Error('Event page did not advance')
        return
      }

      const approvalRead = events.some(event => approvalEvent.test(event.event_type))
        ? this.readApprovals(generation) : undefined
      if (approvalRead) this.invalidateApprovals()
      if (events.some(event => directoryEvent.test(event.event_type))) void this.refreshSidebarDirectory()
      const [changes] = await Promise.all([this.applyEvents(events, generation), approvalRead?.result])

      let approvals: Map<string, ApprovalWire> | undefined
      if (approvalRead) {
        // A local refresh can start while the page waits on its projections.
        // Wait for newer reads in flight, then also account for those already settled.
        while (this.isCurrent(generation) && this.approvalRefresh?.generation === generation) {
          await this.approvalRefresh.result
        }
        if (!this.isCurrent(generation)) return
        const settlement = this.lastApprovalSettlement
        if (settlement?.generation !== generation || settlement.ticket < approvalRead.ticket) {
          throw new Error('Event page has no settled approval check')
        }
        if (!settlement.ok) {
          if (isUnauthorized(settlement.error)) throw settlement.error
          this.approvalBlockedCursor = last.cursor
          this.markApprovalCheckFailed()
          return
        }
        approvals = settlement.approvals
        this.approvalBlockedCursor = null
      }
      if (!this.isCurrent(generation)) return
      this.commitPage(last, events, seen, changes, approvals)
      if (!page.has_more) return
    }
  }

  private async applyEvents(events: EventWire[], generation: number): Promise<EventChanges> {
    const changes: EventChanges = {sessions:new Map(), tasks:new Map(), workflowRuns:new Map()}
    for (const event of events) {
      if (!this.isCurrent(generation)) break
      await this.applyEvent(event, changes)
    }
    return changes
  }

  private async applyEvent(event: EventWire, changes: EventChanges): Promise<void> {
    const id = event.aggregate_id
    switch (event.event_type) {
      case 'session.created': {
        // Payload is only {lifecycle, health}; fetch the full row.
        const session = await this.client.getSession(id)
        changes.sessions.set(session.session_id, session)
        break
      }
      case 'task.created':
      case 'task.accepted':
      case 'task.cancelled':
      case 'task.resumed':
      case 'task.abandoned': {
        const known = changes.tasks.get(id) ?? this.state.tasks.get(id)
        if (known && typeof event.payload.row_version === 'number' &&
          known.row_version >= event.payload.row_version) break
        const task = await this.client.getTask(id)
        if (!known || task.row_version > known.row_version) changes.tasks.set(task.task_run_id, task)
        break
      }
      case 'workflow_run.created':
        await this.refreshRun(id, changes)
        break
      case 'workflow_run.status_changed': {
        const projection = changes.workflowRuns.get(id) ?? this.state.workflowRuns.get(id)
        if (!projection) {
          await this.refreshRun(id, changes)
        } else if (typeof event.payload.row_version !== 'number' ||
          event.payload.row_version > projection.run.row_version) {
          const run = {...projection.run}
          patchRun(run, event.payload)
          changes.workflowRuns.set(id, withRun(projection, run))
        }
        break
      }
      case 'workflow_node.status_changed': {
        const runId = event.payload.workflow_run_id
        if (typeof runId !== 'string') break
        const projection = changes.workflowRuns.get(runId) ?? this.state.workflowRuns.get(runId)
        const index = projection?.view?.nodes.findIndex(row => row.node.node_run_id === id)
        if (!projection || index === -1) {
          // A node from an unseen run or a newly extended graph needs a full view.
          await this.refreshRun(runId, changes, 1)
          break
        }
        const next = {...projection, nodeEventSeq: projection.nodeEventSeq + 1}
        if (projection.view && index !== undefined) {
          const row = projection.view.nodes[index]
          const version = event.payload.row_version
          if (typeof version !== 'number' || version > row.node.row_version) {
            const node = {...row.node}
            if (typeof event.payload.status === 'string') node.status = event.payload.status as WorkflowStatus
            if (typeof version === 'number') node.row_version = version
            const nodes = [...projection.view.nodes]
            nodes[index] = {...row, node}
            next.view = {...projection.view, nodes}
          }
        }
        changes.workflowRuns.set(runId, next)
        break
      }
    }
  }

  private async refreshRun(runId: string, changes: EventChanges, newNodeEvents = 0): Promise<void> {
    const view = await this.client.getRunView(runId)
    const previous = changes.workflowRuns.get(runId) ?? this.state.workflowRuns.get(runId)
    const next = {run:view.run, view, nodeEventSeq:(previous?.nodeEventSeq ?? 0) + newNodeEvents}
    changes.workflowRuns.set(runId, previous && previous.run.row_version > view.run.row_version
      ? withRun(next, previous.run) : next)
  }

  private invalidateApprovals(): void {
    // An owner can settle without an individual decision event. Keep the card
    // mounted with its command state while blocking decisions during the read.
    if (this.state.approvalsError || (this.state.pendingApprovals.size && !this.state.approvalsChecking)) {
      this.patch({approvalsChecking: true, approvalsError: null})
    }
  }

  private markApprovalCheckFailed(): void {
    const approvalsError = '审批状态核对失败，请重试'
    if (this.state.approvalsError !== approvalsError) {
      this.patch({approvalsChecking: true, approvalsError})
    }
  }

  private readApprovals(generation: number): { ticket: number; result: Promise<void> } {
    const ticket = ++this.approvalsTicket
    const active = this.approvalRefresh
    if (active?.generation === generation) return {ticket, result: active.result}

    const request: ApprovalRefresh = {generation, result: Promise.resolve()}
    this.approvalRefresh = request
    request.result = this.fetchApprovals(request)
    return {ticket, result: request.result}
  }

  private async fetchApprovals(request: ApprovalRefresh): Promise<void> {
    const {generation} = request
    try {
      while (this.isCurrent(generation)) {
        const ticket = this.approvalsTicket
        let settlement: ApprovalSettlement
        try {
          const rows = await this.client.listApprovals(true)
          settlement = {generation, ticket, ok: true, approvals: new Map(rows.map(row => [row.approval_id, row]))}
        } catch (error) {
          settlement = {generation, ticket, ok: false, error}
        }
        if (!this.isCurrent(generation)) return
        const previous = this.lastApprovalSettlement
        if (previous?.generation !== generation || ticket >= previous.ticket) {
          this.lastApprovalSettlement = settlement
        }
        if (ticket === this.approvalsTicket) return
      }
    } finally {
      if (this.approvalRefresh === request) this.approvalRefresh = undefined
    }
  }

  private resetApprovalReads(): void {
    this.approvalRefresh = undefined
    this.lastApprovalSettlement = null
    this.approvalBlockedCursor = null
  }

  // Failure / reconnect ---------------------------------------------------------

  private handleSyncFailure(error?: unknown, generation = this.generation): void {
    const unauthorized = isUnauthorized(error)
    if (!this.isCurrent(generation) || (this.recovering && !unauthorized)) return
    const next = ++this.generation
    this.resetApprovalReads()
    this.closeSocket()
    this.recovering = !unauthorized
    this.patch({
      connection: unauthorized ? 'unauthorized' : 'reconnecting',
      pendingApprovals: new Map(), approvalsChecking: false, approvalsError: null,
    })
    if (unauthorized) return
    void this.reconnectLoop(next)
  }

  private async reconnectLoop(generation: number): Promise<void> {
    try {
      while (this.isCurrent(generation)) {
        if (this.attempts >= this.maxReconnectAttempts) {
          this.patch({ connection: 'offline' })
          return
        }
        this.attempts += 1
        await this.sleep(this.backoffMs(this.attempts))
        if (!this.isCurrent(generation)) return
        try {
          await this.resync(generation)
        } catch (error) {
          if (!this.isCurrent(generation)) return
          if (isUnauthorized(error)) {
            this.handleSyncFailure(error, generation)
            return
          }
          continue
        }
        if (!this.isCurrent(generation)) return
        this.recovering = false
        this.openSocket(generation)
        return
      }
    } finally {
      // `recovering` is cleared on success above; on stop/offline the store no
      // longer accepts hint-driven pulls until `retry()` runs.
      if (this.isCurrent(generation) && (
        this.state.connection === 'live' ||
        this.state.connection === 'offline' ||
        this.state.connection === 'unauthorized'
      )) {
        this.recovering = false
      }
    }
  }

  // State plumbing ----------------------------------------------------------------

  private commitPage(
    last: EventWire, events: EventWire[], seen: Set<string>, changes: EventChanges, pendingApprovals: Map<string, ApprovalWire> | undefined,
  ): void {
    for (const id of seen) this.seenEventIds.add(id)
    while (this.seenEventIds.size > 1024) this.seenEventIds.delete(this.seenEventIds.values().next().value!)
    let workflowRuns = this.state.workflowRuns
    if (changes.workflowRuns.size) {
      workflowRuns = new Map(workflowRuns)
      for (const [id, projection] of changes.workflowRuns) {
        const current = workflowRuns.get(id)
        workflowRuns.set(id, current && current.run.row_version > projection.run.row_version
          ? withRun(projection, current.run) : projection)
      }
    }
    this.patch({
      cursor: last.cursor, lastEventAt: last.created_at,
      capabilitiesRevision: this.state.capabilitiesRevision + events.filter(event => event.event_type === 'capabilities.changed').length,
      sessions: changes.sessions.size ? new Map([...this.state.sessions, ...changes.sessions]) : this.state.sessions,
      tasks: mergeVersioned(this.state.tasks, changes.tasks),
      workflowRuns,
      ...(pendingApprovals ? {pendingApprovals, approvalsChecking: false, approvalsError: null} : {}),
    })
  }

  private patch(partial: Partial<SyncState>): void {
    this.state = { ...this.state, ...partial }
    this.emit()
  }

  private emit(): void {
    for (const listener of this.listeners) listener()
  }
}

function withRun(projection: WorkflowRunProjection, run: WorkflowRunWire): WorkflowRunProjection {
  return {...projection, run, view: projection.view && {...projection.view, run}}
}

function mergeVersioned<T extends {row_version: number}>(current: Map<string, T>, incoming: Iterable<[string, T]>): Map<string, T> {
  let merged = current
  for (const [id, row] of incoming) {
    const known = merged.get(id)
    if (known && known.row_version >= row.row_version) continue
    if (merged === current) merged = new Map(current)
    merged.set(id, row)
  }
  return merged
}

function isUnauthorized(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401 && error.code === 'unauthorized'
}

function patchRun(run: WorkflowRunWire, payload: Record<string, unknown>): void {
  const controlChanged =
    ('status' in payload && payload.status !== run.status) ||
    ('pause_requested' in payload && payload.pause_requested !== run.pause_requested) ||
    ('pending_terminal_intent' in payload &&
      payload.pending_terminal_intent !== run.pending_terminal_intent)
  if (typeof payload.status === 'string') run.status = payload.status as WorkflowStatus
  if (typeof payload.row_version === 'number') run.row_version = payload.row_version
  if (typeof payload.pause_requested === 'boolean') run.pause_requested = payload.pause_requested
  if ('result_status' in payload) {
    run.result_status = payload.result_status as WorkflowRunWire['result_status']
  }
  if ('pending_terminal_intent' in payload) {
    run.pending_terminal_intent =
      payload.pending_terminal_intent as WorkflowRunWire['pending_terminal_intent']
  }
  if (typeof payload.superseded_reason === 'string') {
    run.superseded_reason = payload.superseded_reason as WorkflowRunWire['superseded_reason']
  }
  if (controlChanged) {
    delete run.allowed_actions
    delete run.unavailable_actions
  }
}
