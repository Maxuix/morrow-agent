import { ApiError, formatApiError, type ApiClient } from '../api/client'
import type { ChatSnapshot, ChatFrame, InteractionInput, Receipt, ReplyDraft, StageFrame, TimelineItem, WorkflowCardView, WorkflowOperation } from '../api/chat'
import type { ChatSettings } from '../api/settings'
import { VisibleRecheck } from './visibleRecheck'
import { closeSocketBounded } from './workspaceSubscriptions'

export const MAX_HISTORY_ITEMS = 500
export const MAX_HISTORY_BYTES = 4 * 1024 * 1024

export function boundedItems(items: TimelineItem[], older = false): TimelineItem[] {
  const map = new Map(items.map(item => [item.item_id, item]))
  const ordered = [...map.values()].sort((a, b) => a.order_key[0] - b.order_key[0] || a.item_id.localeCompare(b.item_id))
  const kept: TimelineItem[] = []; let bytes = 0
  for (const item of older ? ordered : ordered.reverse()) {
    const size = new TextEncoder().encode(JSON.stringify(item)).length
    if (kept.length >= MAX_HISTORY_ITEMS || bytes + size > MAX_HISTORY_BYTES) break
    kept.push(item); bytes += size
  }
  return older ? kept : kept.reverse()
}
const TERMINAL_WORKFLOW_CARDS = new Set(['completed', 'failed', 'cancelled', 'superseded'])
const TERMINAL_INTERACTION_CARDS = new Set(['settled', 'withdrawn', 'blocked'])

function activeCard(card: WorkflowCardView) {
  return card.run_status ? !TERMINAL_WORKFLOW_CARDS.has(card.run_status)
    : !TERMINAL_INTERACTION_CARDS.has(card.status)
}

function mergeOperations(items: WorkflowOperation[]): WorkflowOperation[] {
  const merged = new Map<string, WorkflowOperation>()
  for (const item of items) {
    const prior = merged.get(item.command_id)
    if (!prior || item.revision >= prior.revision &&
      (item.run?.row_version ?? 0) >= (prior.run?.row_version ?? 0)) merged.set(item.command_id, item)
  }
  return [...merged.values()]
}

function mergeCards(items: WorkflowCardView[]): WorkflowCardView[] {
  return [...new Map(items.map(item => [item.client_message_id, item])).values()]
    .sort((a, b) => b.position - a.position)
}

function cardWindow(items: WorkflowCardView[], next: string | null) {
  const merged = mergeCards(items)
  const workflowCards = merged.slice(0, MAX_HISTORY_ITEMS)
  return {
    workflowCards,
    cardsCursor: merged.length > workflowCards.length ? String(workflowCards.at(-1)!.position) : next,
  }
}

export interface ChatState {
  snapshot: ChatSnapshot | null; items: TimelineItem[]; cursor: string | null
  connection: 'connecting' | 'live' | 'reconnecting' | 'offline'; error: string | null
  lastErrorStatus?: number | null
  loadingHistory: boolean; trimmed: boolean; revision: number; historyGeneration: number
  operations: WorkflowOperation[]; operationCursor: string | null; loadingOperations: boolean
  workflowCards: WorkflowCardView[]; cardsCursor: string | null; loadingCards: boolean; cardsError: string | null
  browsingCardHistory?: boolean
}
export interface ChatSocket {
  onopen: (() => void) | null; onmessage: ((event: {data: string}) => void) | null
  onclose: (() => void) | null
  readyState?: number
  addEventListener?: (type: 'close', listener: () => void) => void
  removeEventListener?: (type: 'close', listener: () => void) => void
  send(text: string): void; close(): void
}
type ScheduleReply = (flush: () => void) => () => void

/** Keep one pending paint, including while the page is hidden. */
export const scheduleReplyPaint: ScheduleReply = flush => {
  let frame: number | null = null
  const cancel = () => {
    if (frame !== null) cancelAnimationFrame(frame)
    frame = null
  }
  const visibilityChanged = () => {
    if (document.visibilityState !== 'visible') cancel()
    else if (frame === null) frame = requestAnimationFrame(() => {
      frame = null
      if (document.visibilityState === 'visible') flush()
    })
  }
  document.addEventListener('visibilitychange', visibilityChanged)
  visibilityChanged()
  return () => {
    cancel()
    document.removeEventListener('visibilitychange', visibilityChanged)
  }
}

const MAX_REPLY_BYTES = 256 * 1024
const replyEncoder = new TextEncoder()

function joinsSurrogatePair(prefix: string, chunk: string): boolean {
  const high = prefix.charCodeAt(prefix.length - 1)
  const low = chunk.charCodeAt(0)
  return high >= 0xd800 && high <= 0xdbff && low >= 0xdc00 && low <= 0xdfff
}

/** One scope, one live socket, bounded history. All callbacks belong to a generation. */
export class ChatStore {
  private state: ChatState = {snapshot: null, items: [], cursor: null, connection: 'connecting', error: null, loadingHistory: false, trimmed: false, revision: 0, historyGeneration: 0,
    operations: [], operationCursor: null, loadingOperations: false,
    workflowCards: [], cardsCursor: null, loadingCards: false, cardsError: null, browsingCardHistory: false,
  }
  private listeners = new Set<() => void>()
  private generation = 0
  private socket: ChatSocket | null = null
  private timer: ReturnType<typeof setTimeout> | null = null
  private attempts = 0
  private started = false
  private stopped = false
  private pausedForManagement = false
  private wasActiveBeforePause = false
  private pendingReply: {snapshot: ChatSnapshot; cancel: () => void} | null = null
  private countedDraft: {draft: ReplyDraft; bytes: number} | null = null
  private snapshotRefresh: {generation: number; again: boolean} | null = null
  private browsingHistory = false
  private browsingOperations = false
  private cardPageIds = new Map<string, Set<string>>()
  private cardHistoryBefore: string | null = null
  private cardWindowVersion = 0
  private recheck = new VisibleRecheck(() => this.recheckWorkflowHistory())
  private workflowRefresh: {generation: number; again: boolean; reconcile: boolean} | null = null
  constructor(private client: ApiClient, readonly workspace: string, readonly session: string,
    private factory: (url: string) => ChatSocket = url => new WebSocket(url) as ChatSocket,
    private onSessionChanged?: () => void, private scheduleReply?: ScheduleReply) {}
  getState = () => this.state
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener) } }
  private patch(value: Partial<ChatState>) { this.state = {...this.state, ...value, revision: this.state.revision + 1}; this.listeners.forEach(f => f()) }
  private takePendingReply() {
    const reply = this.pendingReply
    if (reply === null) return null
    this.pendingReply = null
    reply.cancel()
    return reply.snapshot
  }

  private flushReply() {
    const snapshot = this.takePendingReply()
    if (snapshot !== null) this.patch({snapshot})
  }

  private publishReply(snapshot: ChatSnapshot) {
    if (this.pendingReply !== null) {
      this.pendingReply.snapshot = snapshot
      return
    }
    if (!this.scheduleReply) {
      this.patch({snapshot})
      return
    }
    const reply = {snapshot, cancel: () => {}}
    this.pendingReply = reply
    reply.cancel = this.scheduleReply(() => {
      if (this.pendingReply === reply) this.flushReply()
    })
  }

  private close() {
    if (this.socket) {
      this.socket.onclose = null
      this.socket.onmessage = null
      this.socket.onopen = null
      try {
        this.socket.close()
      } catch {
        // A half-open socket may throw on close; ignore.
      }
      this.socket = null
    }
  }
  stop() {
    this.attempts = 0
    this.stopped = true
    this.started = false
    this.wasActiveBeforePause = false
    this.generation++
    this.close()
    if (this.timer) { clearTimeout(this.timer); this.timer = null }
    this.recheck.stop()
    const snapshot = this.takePendingReply()
    if (snapshot !== null) this.state = {...this.state, snapshot, revision: this.state.revision + 1}
  }
  pauseForManagement(timeoutMs = 500): Promise<{ timedOut: boolean }> {
    if (!this.pausedForManagement) {
      this.wasActiveBeforePause = this.started && !this.stopped
    }
    this.pausedForManagement = true
    this.started = false
    this.generation++
    if (this.timer) { clearTimeout(this.timer); this.timer = null }
    this.recheck.stop()
    const socket = this.socket
    this.socket = null
    return closeSocketBounded(socket, timeoutMs)
  }
  resumeAfterManagement(): void {
    this.pausedForManagement = false
    if (this.wasActiveBeforePause && !this.stopped) {
      this.wasActiveBeforePause = false
      this.attempts = 0
      void this.start()
    }
  }
  async start(initialSnapshot?: Promise<ChatSnapshot | null>) {
    if (this.pausedForManagement) {
      this.stopped = false
      this.wasActiveBeforePause = true
      return
    }
    this.stopped = false
    this.started = true
    const generation = ++this.generation
    this.close(); if (this.timer) { clearTimeout(this.timer); this.timer = null }
    this.recheck.start()
    const previous = this.takePendingReply() ?? this.state.snapshot
    this.patch({snapshot: previous, connection: previous ? 'reconnecting' : 'connecting', error: null,
      loadingHistory: false, loadingOperations: false, loadingCards: false})
    try {
      const initial = initialSnapshot ? await initialSnapshot : null
      if (this.stopped || this.pausedForManagement || generation !== this.generation) return
      const snapshot = initial ?? await this.client.chatSnapshot(this.workspace, this.session)
      if (this.stopped || this.pausedForManagement || generation !== this.generation) return
      // Reconnection can skip more than a history page. Start a contiguous
      // window at the new snapshot and use its cursor to recover the gap.
      this.browsingHistory = false
      if (this.state.snapshot) this.onSessionChanged?.()
      this.patch({snapshot, items: boundedItems(snapshot.timeline.items), cursor: snapshot.timeline.next_cursor, trimmed: false, historyGeneration: generation, ...this.operationsFrom(snapshot)})
      void this.refreshWorkflowHistory(true)
      const socket = this.factory(this.client.chatSocketUrl(this.workspace, this.session)); this.socket = socket
      socket.onopen = () => { if (!this.stopped && !this.pausedForManagement && generation === this.generation) socket.send(JSON.stringify({type: 'subscribe', stream_epoch: snapshot.stream_epoch, after_sequence: snapshot.sequence})) }
      socket.onmessage = event => { if (!this.stopped && !this.pausedForManagement && generation === this.generation) this.frame(event.data) }
      socket.onclose = () => { if (!this.stopped && !this.pausedForManagement && generation === this.generation) this.reconnect() }
    } catch (error) { if (!this.stopped && !this.pausedForManagement && generation === this.generation) this.reconnect(error) }
  }
  private reconnect(error?: unknown) {
    if (this.stopped || this.pausedForManagement) return
    this.generation++; this.close()
    if (this.timer) { clearTimeout(this.timer); this.timer = null }
    this.recheck.stop()
    this.attempts++
    const terminal = this.attempts > 5 || error instanceof ApiError && [401, 403, 404].includes(error.status)
    const snapshot = this.takePendingReply() ?? this.state.snapshot
    this.patch({
      snapshot,
      connection: terminal ? 'offline' : 'reconnecting',
      lastErrorStatus: error instanceof ApiError ? error.status : null,
      error: error instanceof ApiError ? formatApiError(error, '连接中断；正在核对已提交历史。') : '连接中断；正在核对已提交历史。',
    })
    if (!terminal && !this.pausedForManagement && !this.stopped) {
      const reconnectGen = this.generation
      this.timer = setTimeout(() => {
        this.timer = null
        if (!this.stopped && !this.pausedForManagement && reconnectGen === this.generation) void this.start()
      }, Math.min(1000 * 2 ** (this.attempts - 1), 15000))
    }
  }
  retry() { this.attempts = 0; void this.start() }
  private frame(raw: string) {
    let frame: ChatFrame
    try { frame = JSON.parse(raw) as ChatFrame } catch { this.reconnect(); return }
    const snapshot = this.pendingReply?.snapshot ?? this.state.snapshot
    if (!snapshot || frame === null || typeof frame !== 'object') return
    const heartbeat = frame.type === 'heartbeat'
    if ((!heartbeat || frame.workspace_id !== undefined || frame.session_id !== undefined) &&
        (frame.workspace_id !== this.workspace || frame.session_id !== this.session)) return
    if (!Number.isSafeInteger(frame.sequence) || frame.sequence < 0) return
    if (frame.type === 'resync_required' || frame.stream_epoch !== snapshot.stream_epoch || frame.sequence > snapshot.sequence + (heartbeat ? 0 : 1)) { this.reconnect(); return }
    if (heartbeat && frame.sequence < snapshot.sequence) return
    if (!['heartbeat','reply_started','reply_delta','reply_committed','stage','queue_changed','run_state','hello'].includes(frame.type)) return
    this.attempts = 0
    if (this.state.connection !== 'live') this.patch({connection: 'live', error: null})
    if (frame.type === 'heartbeat' || frame.type === 'hello') {
      this.flushReply()
      return
    }
    if (frame.sequence <= snapshot.sequence) return
    const next = {...snapshot, sequence: frame.sequence}
    if (frame.type === 'reply_started') next.draft = {message_id: frame.message_id!, text: '', revision: 0}
    if (frame.type === 'reply_delta' && !this.state.items.some(item => item.item_id === frame.message_id)) {
      const prior = next.draft?.message_id === frame.message_id ? next.draft : null
      const prefix = prior?.text ?? ''
      const chunk = frame.payload.text ?? ''
      const priorBytes = this.countedDraft && this.countedDraft.draft === prior
        ? this.countedDraft.bytes : prefix ? replyEncoder.encode(prefix).length : 0
      // A surrogate pair split across two chunks combines two 3-byte replacements into 4 bytes.
      const bytes = priorBytes + replyEncoder.encode(chunk).length - (joinsSurrogatePair(prefix, chunk) ? 2 : 0)
      if (bytes > MAX_REPLY_BYTES) { this.reconnect(); return }
      next.draft = {message_id: frame.message_id!, text: prefix + chunk, revision: (next.draft?.revision ?? 0) + 1}
      this.countedDraft = {draft: next.draft, bytes}
      this.publishReply(next)
      return
    }
    if (frame.type === 'stage') {
      // Stage changes update the run card locally; a progress event never
      // justifies pulling the full timeline again.
      const stages = new Map((next.stages ?? []).map(s => [s.node_run_id, s]))
      stages.set(frame.payload.node_run_id!, frame.payload as StageFrame)
      next.stages = [...stages.values()].slice(-64)
    }
    if (frame.type === 'run_state' && frame.payload.discard_message_id === next.draft?.message_id) next.draft = null
    // Publish pending text with the next control or terminal frame. Keep it until it is durable.
    this.takePendingReply()
    this.patch({snapshot: next})
    if (frame.type === 'queue_changed') {
      this.onSessionChanged?.()
      void this.refreshWorkflowHistory()
    }
    if (['reply_committed', 'queue_changed', 'run_state'].includes(frame.type)) void this.refresh()
  }
  async refresh() {
    const generation = this.generation
    if (this.snapshotRefresh?.generation === generation) {
      this.snapshotRefresh.again = true
      return
    }
    const request = {generation, again: false}
    this.snapshotRefresh = request
    try {
      do {
        request.again = false
        const fresh = await this.client.chatSnapshot(this.workspace, this.session)
        if (this.stopped || generation !== this.generation) return
        const current = this.pendingReply?.snapshot ?? this.state.snapshot
        // Snapshot watermark may be behind frames received while HTTP was in flight.
        // The merge protects the draft and locally received stage frames from an
        // older HTTP response overwriting newer streamed state.
        const snapshot = current && current.stream_epoch === fresh.stream_epoch && current.sequence > fresh.sequence
          ? {...fresh, sequence: current.sequence, draft: current.draft, stages: current.stages} : fresh
        if (snapshot.draft && fresh.timeline.items.some(i => i.item_id === snapshot.draft!.message_id)) snapshot.draft = null
        const incoming = !fresh.timeline.reset && this.missingLatest
          ? fresh.timeline.items.filter(i => this.state.items.some(old => old.item_id === i.item_id))
          : fresh.timeline.items
        const last = this.state.items.at(-1)
        const first = incoming[0]
        const restart = fresh.timeline.reset || (last && first && !this.missingLatest &&
          first.order_key[0] > last.order_key[0] + 1 && !!fresh.timeline.next_cursor)
        if (restart) this.browsingHistory = false
        const all = restart ? incoming : [...this.state.items, ...incoming]
        const merged = boundedItems(all, this.browsingHistory)
        const trimmed = merged.length < new Set(all.map(i => i.item_id)).size
        const queueChanged =
          current !== null &&
          (current.queue.paused !== snapshot.queue.paused ||
            current.queue.revision !== snapshot.queue.revision)
        const operations = this.operationsFrom(snapshot)
        this.takePendingReply()
        this.patch({snapshot, items: merged, ...operations, trimmed: !restart && (this.state.trimmed || trimmed),
          cursor: restart || !this.state.items.length || trimmed && !this.browsingHistory
            ? fresh.timeline.next_cursor : this.state.cursor})
        if (queueChanged) this.onSessionChanged?.()
      } while (request.again)
    } catch (error) { if (!this.stopped && generation === this.generation) this.patch({error: error instanceof ApiError ? error.message : '刷新失败，可重试'}) }
    finally { if (this.snapshotRefresh === request) this.snapshotRefresh = null }
  }
  private operationsFrom(snapshot: ChatSnapshot): Partial<ChatState> {
    const items = snapshot.workflow_operations ?? []
    const ids = new Set(items.map(item => item.command_id))
    const current = this.state.operations
    return {
      operations: mergeOperations([...(this.browsingOperations ? current : current.filter(item => ids.has(item.command_id))), ...items]),
      operationCursor: this.browsingOperations ? this.state.operationCursor : snapshot.workflow_operations_next_cursor ?? null,
    }
  }

  updateOperation(item: WorkflowOperation) {
    if (this.stopped) return
    this.patch({operations: mergeOperations([...this.state.operations, item])})
  }

  async olderOperations() {
    const {operationCursor, loadingOperations} = this.state
    if (!operationCursor || loadingOperations) return
    const generation = this.generation
    this.patch({loadingOperations: true})
    try {
      const page = await this.client.workflowOperations(this.workspace, this.session, operationCursor)
      if (generation !== this.generation) return
      this.browsingOperations = true
      this.patch({operations: mergeOperations([...page.operations, ...this.state.operations]),
        operationCursor: page.next_cursor})
    } finally {
      if (generation === this.generation) this.patch({loadingOperations: false})
    }
  }

  async olderCards() {
    const {cardsCursor, loadingCards} = this.state
    if (!cardsCursor || loadingCards || this.stopped) return
    const generation = this.generation
    const window = this.cardWindowVersion
    this.patch({loadingCards: true, cardsError: null})
    try {
      const page = await this.client.chatWorkflows(this.workspace, this.session, cardsCursor)
      if (generation !== this.generation || window !== this.cardWindowVersion ||
        cardsCursor !== this.state.cardsCursor) return
      if (this.cardHistoryBefore !== null || this.state.workflowCards.length >= MAX_HISTORY_ITEMS) {
        this.cardHistoryBefore = cardsCursor
        this.cardPageIds.clear()
        this.cardWindowVersion++
        this.patch({...cardWindow(page.items, page.next_cursor), browsingCardHistory: true})
      } else {
        this.cardPageIds.set(cardsCursor, new Set(page.items.map(item => item.client_message_id)))
        const next = cardWindow([...this.state.workflowCards, ...page.items], page.next_cursor)
        this.pruneCardPages(next.workflowCards)
        this.patch(next)
      }
    } catch (error) {
      if (generation === this.generation && window === this.cardWindowVersion) {
        this.patch({cardsError: (error as Error).message})
      }
    } finally {
      if (generation === this.generation) this.patch({loadingCards: false})
    }
  }

  async latestCards() {
    this.cardPageIds.clear()
    this.cardHistoryBefore = null
    this.cardWindowVersion++
    this.patch({workflowCards: [], cardsCursor: null, browsingCardHistory: false, cardsError: null})
    await this.refreshWorkflowHistory()
  }

  private recheckWorkflowHistory() {
    // Re-read durable state on visibility restoration or if a notice was lost.
    if (this.state.snapshot) void this.refresh()
    void this.refreshWorkflowHistory(true)
  }

  private async refreshWorkflowHistory(reconcile = false) {
    if (this.stopped || globalThis.document?.hidden) return
    const generation = this.generation
    if (this.workflowRefresh?.generation === generation) {
      this.workflowRefresh.again = true
      this.workflowRefresh.reconcile ||= reconcile
      return
    }
    const request = {generation, again: false, reconcile}
    this.workflowRefresh = request
    try {
      do {
        request.again = false
        const recheck = request.reconcile
        request.reconcile = false
        await Promise.all([this.refreshCards(generation, recheck), this.refreshOlderOperations(generation)])
      } while (request.again && generation === this.generation && !globalThis.document?.hidden)
    } finally {
      if (this.workflowRefresh === request) this.workflowRefresh = null
    }
  }

  private async refreshCards(generation: number, reconcile: boolean) {
    const window = this.cardWindowVersion
    const before = this.cardHistoryBefore
    try {
      const active = this.state.workflowCards.filter(activeCard)
      if (before !== null && !reconcile && active.length === 0) return
      const activeIds = new Set(active.map(item => item.client_message_id))
      const cursors = before === null ? [
        undefined,
        ...[...this.cardPageIds].filter(([, ids]) => [...ids].some(id => activeIds.has(id)))
          .map(([cursor]) => cursor),
      ] : [before]
      const [first, ...older] = await Promise.all(cursors
        .map(cursor => this.client.chatWorkflows(this.workspace, this.session, cursor)))
      if (generation !== this.generation || window !== this.cardWindowVersion) return
      const current = this.state.workflowCards
      const headOverlaps = !current.length || !first.items.length ||
        first.items.at(-1)!.position <= current[0].position
      if (before !== null || !this.cardPageIds.size || !headOverlaps) {
        if (!headOverlaps) this.cardPageIds.clear()
        this.patch({...cardWindow(first.items, first.next_cursor), cardsError: null})
        return
      }
      const olderItems = older.flatMap(page => page.items)
      const seen = new Set([...first.items, ...olderItems].map(item => item.client_message_id))
      const oldestHeadPosition = first.items.at(-1)?.position
      const additional: WorkflowCardView[] = []
      if (oldestHeadPosition !== undefined) {
        // Cards pushed out of a previous head have no older-page cursor yet.
        // Start each lookup just above the highest still-uncovered position.
        for (const card of active) {
          if (card.position >= oldestHeadPosition || seen.has(card.client_message_id)) continue
          const cursor = String(card.position + 1)
          const page = await this.client.chatWorkflows(this.workspace, this.session, cursor)
          if (generation !== this.generation || window !== this.cardWindowVersion) return
          const ids = new Set(page.items.map(item => item.client_message_id))
          ids.forEach(id => seen.add(id))
          this.cardPageIds.set(cursor, ids)
          additional.push(...page.items)
        }
      }
      const next = cardWindow([
        ...this.state.workflowCards, ...olderItems, ...additional, ...first.items,
      ], this.state.cardsCursor)
      this.pruneCardPages(next.workflowCards)
      this.patch({...next, cardsError: null})
    } catch (error) {
      if (generation === this.generation && window === this.cardWindowVersion) {
        this.patch({cardsError: (error as Error).message})
      }
    }
  }

  private pruneCardPages(cards: WorkflowCardView[]) {
    const visible = new Set(cards.map(item => item.client_message_id))
    for (const [cursor, ids] of this.cardPageIds) {
      if (![...ids].some(id => visible.has(id))) this.cardPageIds.delete(cursor)
    }
  }

  private async refreshOlderOperations(generation: number) {
    const head = new Set(this.state.snapshot?.workflow_operations?.map(item => item.command_id))
    const ids = this.state.operations.filter(item => !head.has(item.command_id) &&
      (item.state === 'pending' || item.run?.allowed_actions.length)).map(item => item.command_id)
    const requests = []
    for (let offset = 0; offset < ids.length; offset += 20) {
      requests.push(this.client.workflowOperationDetails(this.workspace, this.session, ids.slice(offset, offset + 20)))
    }
    if (!requests.length) return
    try {
      const pages = await Promise.all(requests)
      if (generation !== this.generation) return
      this.patch({operations: mergeOperations([...this.state.operations, ...pages.flatMap(page => page.operations)])})
    } catch { /* A later session change or reconciliation retries the read. */ }
  }

  async older() {
    if (!this.state.cursor || this.state.loadingHistory) return
    this.browsingHistory = true
    const generation = this.generation; const cursor = this.state.cursor
    this.patch({loadingHistory: true})
    try {
      const page = await this.client.chatHistory(this.workspace, this.session, cursor)
      if (this.stopped || generation !== this.generation || cursor !== this.state.cursor) return
      if (page.reset) { this.latest(); return }
      const all = [...page.items, ...this.state.items]; const items = boundedItems(all, true)
      this.patch({items, cursor: page.next_cursor, trimmed: this.state.trimmed || items.length < new Set(all.map(i => i.item_id)).size})
    } catch { if (!this.stopped && generation === this.generation) this.patch({error: '历史加载失败，请重试'}) }
    finally { if (!this.stopped && generation === this.generation) this.patch({loadingHistory: false}) }
  }
  get missingLatest() { return this.browsingHistory && this.state.trimmed }
  followLatest() { this.browsingHistory = false }
  latest() { this.browsingHistory = false; this.patch({items: [], cursor: null, trimmed: false}); void this.start() }
}

export const DRAFT_KEY = 'morrow.chatDrafts.v1'
export const MAX_DRAFTS = 20
export const MAX_DRAFT_CHARS = 4096
export interface DraftWorkflow {
  reference: NonNullable<InteractionInput['workflow_reference']>
  label: string
}
interface SavedDraft {
  text: string
  settings?: ChatSettings
  workflow?: DraftWorkflow
  origin?: string
  sentId?: string
}
function matchesSentDraft(text: string, workflow: DraftWorkflow | null | undefined, input: InteractionInput) {
  const sent = input.workflow_reference ?? input.workflow
  if (!sent && (input.intent === 'steer' || input.intent === 'follow_up')) return text === input.text
  return text === input.text &&
    workflow?.reference.workflow_definition_id === sent?.workflow_definition_id &&
    workflow?.reference.workflow_revision_id === sent?.workflow_revision_id
}

export class DraftStorage {
  constructor(private storage: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>) {}
  private records(): Record<string, string | SavedDraft> {
    try { const value: Record<string, string | SavedDraft> = JSON.parse(this.storage.getItem(DRAFT_KEY) ?? '{}')
      if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
      return Object.fromEntries(Object.entries(value).filter(([key, record]) => {
        const text = typeof record === 'string' ? record : record?.text
        return key.length < 300 && typeof text === 'string' && text.length <= MAX_DRAFT_CHARS
      }).slice(0, MAX_DRAFTS))
    } catch { return {} }
  }
  entries(): Record<string, string> {
    return Object.fromEntries(Object.entries(this.records()).map(([key, value]) => [key, typeof value === 'string' ? value : value.text]))
  }
  key(workspace: string, session: string) { return JSON.stringify([workspace, session]) }
  readDraft(workspace: string, session: string): SavedDraft {
    const value = this.records()[this.key(workspace, session)]
    return typeof value === 'string' ? {text: value} : value ?? {text: ''}
  }
  // Each edit replaces the saved record, invalidating the previous send even
  // if the user types the exact same text again. Never send this tag to Core.
  markSent(workspace: string, session: string, sentId: string) {
    const entries = this.records()
    const key = this.key(workspace, session)
    const value = entries[key]
    if (value === undefined) return
    entries[key] = {...(typeof value === 'string' ? {text: value} : value), sentId}
    this.storage.setItem(DRAFT_KEY, JSON.stringify(entries))
  }
  matchesSent(workspace: string, session: string, input: InteractionInput) {
    const saved = this.readDraft(workspace, session)
    return saved.sentId === input.client_message_id && matchesSentDraft(saved.text, saved.workflow, input)
  }
  read(workspace: string, session: string) { return this.readDraft(workspace, session).text }
  write(workspace: string, session: string, text: string, settings?: ChatSettings | null, workflow?: DraftWorkflow | null) {
    const entries = this.records(); const key = this.key(workspace, session)
    const prior = entries[key]
    const previous = typeof prior === 'object' ? prior : undefined
    const binding = settings === undefined ? previous?.settings : settings
    const selection = workflow === undefined ? previous?.workflow : workflow
    if (text.length > MAX_DRAFT_CHARS) throw new Error('草稿最多 4096 字符，请拆分输入。')
    if ((text || binding || selection) && prior === undefined && Object.keys(entries).length >= MAX_DRAFTS) throw new Error('已保留 20 个会话草稿。请清理一个草稿后再切换会话；当前输入仍留在此页。')
    if (binding || selection) entries[key] = {
      text, settings: binding ?? undefined, workflow: selection ?? undefined, origin: previous?.origin,
    }
    else if (text) entries[key] = text
    else delete entries[key]
    try { this.storage.setItem(DRAFT_KEY, JSON.stringify(entries)) } catch { throw new Error('浏览器无法保存草稿，请复制当前输入或清理草稿后再离开。') }
  }
  remove(key: string) { const entries = this.records(); delete entries[key]; this.storage.setItem(DRAFT_KEY, JSON.stringify(entries)) }
  finishMove(workspace: string, session: string) {
    const entries = this.records()
    const key = this.key(workspace, session)
    const saved = entries[key]
    if (typeof saved !== 'object' || !saved.origin) return
    if (saved.text || saved.workflow) entries[key] = {text: saved.text, workflow: saved.workflow}
    else delete entries[key]
    this.storage.setItem(DRAFT_KEY, JSON.stringify(entries))
  }
  move(workspace: string, from: string, to: string) {
    const entries = this.records(); const source = this.key(workspace, from); const target = this.key(workspace, to)
    const draft = entries[source]
    if (draft === undefined || source === target) return
    if (entries[target] === undefined) entries[target] = typeof draft === 'string' ? draft : {...draft, origin: from}
    delete entries[source]
    this.storage.setItem(DRAFT_KEY, JSON.stringify(entries))
  }
}

/** One editable draft for the lifetime of the mounted workspace/session. */
export class SessionDraft {
  private unsavedSend?: string
  private text: string
  private workflow: DraftWorkflow | null
  private error: string | null = null
  private listeners = new Set<() => void>()

  constructor(private storage: DraftStorage, private workspace: string, private session: string) {
    const saved = storage.readDraft(workspace, session)
    this.text = saved.text
    this.workflow = saved.workflow ?? null
  }

  getText = () => this.text
  getWorkflow = () => this.workflow
  getError = () => this.error
  subscribe = (listener: () => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  setText = (text: string) => this.save(text, this.workflow)
  setWorkflow = (workflow: DraftWorkflow | null) => this.save(this.text, workflow)
  clear = () => this.save('', null)

  markSent(input: InteractionInput) {
    if (this.error) { this.unsavedSend = input.client_message_id; return }
    this.storage.markSent(this.workspace, this.session, input.client_message_id)
  }

  clearSent(input: InteractionInput) {
    if (!matchesSentDraft(this.text, this.workflow, input)) return false
    if (!this.storage.matchesSent(this.workspace, this.session, input)) {
      if (this.unsavedSend !== input.client_message_id) return false
      this.unsavedSend = undefined
      this.syncClearedSend(input)
      return true
    }
    this.clear()
    return this.error === null
  }

  // A send from an earlier mount may settle after this draft was reopened.
  syncClearedSend(input: InteractionInput) {
    if (!matchesSentDraft(this.text, this.workflow, input)) return
    this.text = ''
    this.workflow = null
    this.error = null
    this.listeners.forEach(listener => listener())
  }

  private save(text: string, workflow: DraftWorkflow | null) {
    this.unsavedSend = undefined
    this.text = text
    this.workflow = workflow
    try {
      this.storage.write(this.workspace, this.session, text, undefined, workflow)
      this.error = null
    } catch (cause) {
      this.error = (cause as Error).message
    }
    this.listeners.forEach(listener => listener())
  }
}

const ADMITTED_INTERACTION_STATUSES = new Set(['queued', 'consumed', 'withdrawn', 'blocked', 'settled'])

export function chatReceiptAccepted(receipt: Receipt | null | undefined, input: InteractionInput) {
  return receipt?.client_message_id === input.client_message_id &&
    ADMITTED_INTERACTION_STATUSES.has(receipt.status) &&
    (receipt.disposition === undefined || receipt.disposition === 'accepted' || receipt.disposition === 'replay')
}

export async function admitChat(client: ApiClient, workspace: string, session: string, input: InteractionInput, retry: boolean) {
  const id = input.client_message_id
  if (retry) {
    try { return {receipt: await client.chatReceipt(workspace, session, id)} }
    catch (error) { if (!(error instanceof ApiError) || error.status !== 404) throw error }
  }
  try { return {receipt: await client.chatSend(workspace, session, input)} }
  catch (error) {
    if (!(error instanceof ApiError) || !error.admissionRejected) throw error
    const receipt = await client.chatDiscard(workspace, session, id)
    return {receipt, rejection: receipt ? undefined : error.message}
  }
}

export const OUTBOX_KEY = 'morrow.chatOutbox.v1'
export class OutboxStorage {
  constructor(private storage: Pick<Storage, 'getItem'|'setItem'>) {}
  private entries(): Record<string, import('../api/chat').InteractionInput> {
    try { return JSON.parse(this.storage.getItem(OUTBOX_KEY) ?? '{}') } catch { return {} }
  }
  read(workspace: string, session: string): import('../api/chat').InteractionInput | null { return this.entries()[JSON.stringify([workspace,session])] ?? null }
  write(workspace: string, session: string, input: import('../api/chat').InteractionInput | null) {
    const key = JSON.stringify([workspace,session]); const entries=this.entries()
    if (input && !entries[key] && Object.keys(entries).length >= 20) throw new Error('已有 20 个未核对的发送，请先返回原会话核对回执。')
    if (input) entries[key]=input; else delete entries[key]
    this.storage.setItem(OUTBOX_KEY, JSON.stringify(entries))
  }
}
