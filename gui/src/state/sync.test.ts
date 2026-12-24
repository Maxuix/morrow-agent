import { beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../api/client'
import type {
  ApprovalWire,
  EventWire,
  NodeViewWire,
  RunViewWire,
  SessionWire,
  TaskRunWire,
  WorkflowRunWire,
} from '../api/types'
import { SidebarStore } from './sidebar'
import { SyncStore, type SyncStoreOptions } from './sync'
import type { Sleep, WebSocketFactory, WebSocketLike } from './sync'

// Fakes -------------------------------------------------------------------------

interface FakeReply {
  status?: number
  body?: unknown
  headers?: Record<string, string>
}

type Handler = (url: URL) => FakeReply | Promise<FakeReply>

/** Scripted fetch: routes by pathname, records every request. */
class FakeCore {
  readonly urls: string[] = []
  readonly counts = new Map<string, number>()
  private readonly handlers = new Map<string, Handler>()

  constructor() {
    this.on('/v1/sessions', () => ({ body: { sessions: [], next_cursor: null } }))
    this.on('/v1/events', () => ({ body: { events: [], latest_cursor: 0, has_more: false } }))
    this.on('/v1/approvals', () => ({ body: { approvals: [] } }))
  }

  on(path: string, handler: Handler): this {
    this.handlers.set(path, handler)
    return this
  }

  count(path: string): number {
    return this.counts.get(path) ?? 0
  }

  readonly fetchImpl: typeof fetch = async (input) => {
    const url = new URL(String(input), 'http://morrow.test')
    this.urls.push(url.pathname + url.search)
    this.counts.set(url.pathname, this.count(url.pathname) + 1)
    const handler = this.handlers.get(url.pathname)
    if (!handler) {
      return new Response(
        JSON.stringify({ error: { code: 'not_found', message: `no route: ${url.pathname}` } }),
        { status: 404 },
      )
    }
    const reply = await handler(url)
    return new Response(JSON.stringify(reply.body ?? null), {
      status: reply.status ?? 200,
      headers: reply.headers,
    })
  }
}

class FakeWebSocket implements WebSocketLike {
  static instances: FakeWebSocket[] = []

  onmessage: ((event: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  closed = false

  constructor(readonly url: string) {
    FakeWebSocket.instances.push(this)
  }

  close(): void {
    this.closed = true
  }

  serverSend(message: unknown): void {
    this.onmessage?.({ data: JSON.stringify(message) })
  }

  serverClose(): void {
    this.onclose?.()
  }
}

// Fixtures ------------------------------------------------------------------------

const T0 = '2026-09-03T00:00:00Z'

function makeRun(overrides: Partial<WorkflowRunWire> = {}): WorkflowRunWire {
  return {
    workflow_run_id: 'wrun_1',
    workflow_revision_id: 'wrev_1',
    root_task_run_id: 'task_1',
    status: 'queued',
    row_version: 1,
    started_at: null,
    completed_at: null,
    budget_snapshot: {
      max_agent_generation_requests: 100,
      default_node_max_agent_generation_requests: 10,
      admission_timeout_seconds: 60,
      max_concurrency: 2,
    },
    admission_deadline_at: '2026-09-03T00:01:00Z',
    input_artifacts: [
      { name: 'task', artifact_id: 'art_1', contract: { kind: 'TaskContract', version: 1 } },
    ],
    result_status: null,
    pending_terminal_intent: null,
    pause_requested: false,
    run_relation: 'initial',
    lineage_budget_root_run_id: null,
    parent_run_id: null,
    superseded_reason: null,
    ...overrides,
  }
}

function makeNodeView(overrides: Partial<NodeViewWire['node']> = {}): NodeViewWire {
  return {
    node: {
      node_run_id: 'nrun_1',
      workflow_run_id: 'wrun_1',
      node_id: 'plan',
      status: 'queued',
      attempt: 1,
      row_version: 1,
      started_at: null,
      completed_at: null,
      conversation_session_id: null,
      leaf_task_run_id: null,
      agent_run_id: null,
      effective_node_generation_request_cap: null,
      ...overrides,
    },
    output_bindings: [],
    artifacts: [],
    approval_pending: false,
    agent_generation_request_count: 0,
  }
}

function makeRunView(run: WorkflowRunWire, nodes: NodeViewWire[] = []): RunViewWire {
  return {
    run,
    revision: {},
    nodes,
    input_artifacts: [],
    agent_generation_request_count: 0,
    lineage_agent_generation_request_count: 0,
    inherited_artifacts: [],
    effective_outputs: [],
    usage_availability: 'unavailable',
    terminal_outcome: null,
    actionable_status: null,
    pre_run_summary: {
      node_count: 0,
      models: [],
      providers: [],
      max_agent_generation_requests: null,
      default_node_max_agent_generation_requests: null,
      admission_timeout_seconds: null,
      max_concurrency: 1,
      writer_node_ids: [],
    },
  }
}

function makeSession(id = 'ses_1'): SessionWire {
  return {
    session_id: id,
    lifecycle: 'active',
    health: 'ok',
    created_at: T0,
    updated_at: T0,
    current_task_run_id: null,
    parent_session_id: null,
  }
}

function makeTask(overrides: Partial<TaskRunWire> = {}): TaskRunWire {
  return {
    task_run_id: 'task_1',
    session_id: 'ses_1',
    purpose: 'user',
    status: 'open',
    attempt: 1,
    row_version: 1,
    created_at: T0,
    updated_at: T0,
    accepted_at: null,
    closed_at: null,
    ...overrides,
  }
}

function makeApproval(id = 'ap_1'): ApprovalWire {
  return {
    approval_id: id,
    tool_execution_id: 'tex_1',
    tool_name: 'shell',
    session_id: 'ses_1',
    task_run_id: 'task_1',
    agent_run_id: 'arun_1',
    workflow_run_id: null,
    node_run_id: null,
    node_id: null,
    agent_id: null,
    effect_class: 'reconcileable_file_write',
    risk_level: 'medium',
    session_scope_allowed: true,
    affected_objects: [],
    granted_scope: null,
    requested_scope: 'workspace-write',
    preview: ['$ pnpm test'],
    resolution: 'pending',
    created_at: T0,
    expires_at: '2026-09-03T01:00:00Z',
    resolved_at: null,
    row_version: 1,
  }
}

function makeEvent(
  cursor: number,
  eventType: string,
  aggregateKind: string,
  aggregateId: string,
  payload: Record<string, unknown>,
  eventId?: string,
): EventWire {
  return {
    cursor,
    event_id: eventId ?? `evt_${cursor}`,
    event_type: eventType,
    aggregate_kind: aggregateKind,
    aggregate_id: aggregateId,
    payload,
    created_at: `2026-09-03T00:00:${String(cursor).padStart(2, '0')}Z`,
  }
}

// Helpers ----------------------------------------------------------------------------

const instantSleep: Sleep = async () => {}

function makeStore(core: FakeCore, options: { sleep?: Sleep; token?: string; maxReconnectAttempts?: number; extra?: Partial<SyncStoreOptions> } = {}): SyncStore {
  const token = options.token ?? 'tok'
  const client = new ApiClient({ baseUrl: '', token, fetchImpl: core.fetchImpl })
  const wsFactory: WebSocketFactory = (url) => new FakeWebSocket(url)
  return new SyncStore({
    client,
    token,
    wsFactory,
    sleep: options.sleep ?? instantSleep,
    maxReconnectAttempts: options.maxReconnectAttempts,
    ...options.extra,
  })
}

/** Let every queued microtask/macrotask chain settle; no wall-clock assertion. */
async function flush(rounds = 20): Promise<void> {
  for (let index = 0; index < rounds; index += 1) {
    await new Promise<void>((resolve) => setTimeout(resolve, 0))
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return {promise, resolve}
}

// Let already scheduled promise continuations run without a time delay.
const idle = () => new Promise<void>(resolve => setImmediate(resolve))

function lastSocket(): FakeWebSocket {
  const socket = FakeWebSocket.instances.at(-1)
  if (!socket) throw new Error('no websocket was opened')
  return socket
}

beforeEach(() => {
  FakeWebSocket.instances = []
})

// Tests -------------------------------------------------------------------------------

describe('SyncStore', () => {
  it('renews an approval read that settled before the snapshot cursor', async () => {
    const core = new FakeCore()
    const snapshot = deferred<FakeReply>()
    const approval = makeApproval()
    core.on('/v1/snapshot', () => snapshot.promise)
    const store = makeStore(core)
    const starting = store.start()
    await store.refreshPendingApprovals(true)
    core.on('/v1/approvals', () => ({body:{approvals:[approval]}}))
    snapshot.resolve({body:{cursor:5, workflow_runs:[], pending_approvals:[approval]}})
    await starting
    expect(store.getState().cursor).toBe(5)
    expect(store.getState().pendingApprovals.get(approval.approval_id)).toEqual(approval)
    store.stop()
  })

  it('refreshes a burst of 100 ordered node events once per dependency', async () => {
    const core = new FakeCore()
    const events = Array.from({length:100}, (_, index) => makeEvent(index + 1, 'workflow_node.status_changed',
      'workflow_node', 'node_1', {workflow_run_id:'wrun_1', status:'running', row_version:index + 2}))
    core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[makeRun()], pending_approvals:[]}}))
    core.on('/v1/events', () => ({body:{events, latest_cursor:100, has_more:false}}))
    const directoryRequests: string[] = []
    const sidebar = new SidebarStore({
      searchSessions: async (workspace: string) => {
        directoryRequests.push(workspace)
        return {sessions:[makeSession()], next_cursor:null}
      },
    } as unknown as ApiClient, {storage:null})
    const refreshDirectory = () => sidebar.syncWorkspace('ws_active')
    const store = makeStore(core, {extra: {refreshDirectory}})
    let notifications = 0
    store.subscribe(() => { notifications++ })
    await store.start()
    lastSocket().serverSend({type:'hello', latest_cursor:0})
    await flush()
    const originalProjection = store.getState().workflowRuns.get('wrun_1')
    const originalMap = store.getState().workflowRuns
    notifications = 0
    directoryRequests.length = 0
    lastSocket().serverSend({type:'cursor', latest_cursor:100})
    await flush()
    const counts = {notifications, approvals:core.count('/v1/approvals'), directory:directoryRequests.length}
    console.info('B5 burst requests', JSON.stringify(counts))
    expect(counts).toEqual({notifications:1, approvals:1, directory:1})
    expect(directoryRequests).toEqual(['ws_active'])
    expect(store.getState().cursor).toBe(100)
    expect(store.getState().workflowRuns).not.toBe(originalMap)
    expect(originalProjection?.nodeEventSeq).toBe(0)
    expect(store.getState().workflowRuns.get('wrun_1')?.nodeEventSeq).toBe(100)
    store.stop()
  })

  it('keeps snapshot and event sync live while the sidebar directory returns 503', async () => {
    const core = new FakeCore()
    const approval = makeApproval()
    const node = makeEvent(1, 'workflow_node.status_changed', 'workflow_node', 'node_1',
      {workflow_run_id:'wrun_1'})
    core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[makeRun()], pending_approvals:[approval]}}))
    core.on('/v1/events', () => ({body:{events:[node], latest_cursor:1, has_more:false}}))
    core.on('/v1/approvals', () => ({body:{approvals:[approval]}}))
    const directoryPath = '/v1/workspaces/ws_active/sessions'
    core.on(directoryPath, () => ({status:503, body:{error:{code:'unavailable'}}}))
    const sidebar = new SidebarStore(new ApiClient({baseUrl:'', token:'tok', fetchImpl:core.fetchImpl}),
      {storage:null})
    const store = makeStore(core, {extra:{refreshDirectory: () => sidebar.syncWorkspace('ws_active')}})
    await store.start()
    const socket = lastSocket()
    socket.serverSend({type:'hello', latest_cursor:0})
    expect(store.getState().connection).toBe('live')
    expect(store.getState().pendingApprovals.get(approval.approval_id)).toEqual(approval)

    socket.serverSend({type:'cursor', latest_cursor:1})
    await idle()
    expect(store.getState()).toMatchObject({connection:'live', cursor:1, approvalsChecking:false})
    expect(store.getState().pendingApprovals.get(approval.approval_id)).toEqual(approval)
    expect(store.getState().workflowRuns.get('wrun_1')?.nodeEventSeq).toBe(1)
    expect(core.count(directoryPath)).toBe(2)
    expect(sidebar.getState().errors.ws_active).toBe('会话列表加载失败')
    core.on(directoryPath, () => ({body:{sessions:[makeSession()], next_cursor:null}}))
    await sidebar.refreshWorkspace('ws_active')
    expect(sidebar.getState().errors.ws_active).toBe('')
  })

  it('keeps decisions locked after a manual 500 and unlocks them after a retry', async () => {
    const core = new FakeCore()
    const approval = makeApproval()
    core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[], pending_approvals:[approval]}}))
    core.on('/v1/approvals', () => ({status:500, body:{error:{code:'internal'}}}))
    const store = makeStore(core)
    await store.start()
    lastSocket().serverSend({type:'hello', latest_cursor:0})
    await store.refreshPendingApprovals(true)
    expect(store.getState()).toMatchObject({
      connection:'live', cursor:0, approvalsChecking:true, approvalsError:'审批状态核对失败，请重试',
    })
    expect(store.getState().pendingApprovals.get(approval.approval_id)).toEqual(approval)

    core.on('/v1/approvals', () => ({body:{approvals:[approval]}}))
    await store.refreshPendingApprovals(true)
    expect(store.getState()).toMatchObject({connection:'live', approvalsChecking:false, approvalsError:null})
  })

  it('handles a manual approval 401 through the unauthorized connection state', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[], pending_approvals:[makeApproval()]}}))
    core.on('/v1/approvals', () => ({status:401, body:{error:{code:'unauthorized'}}}))
    const store = makeStore(core)
    await store.start()
    lastSocket().serverSend({type:'hello', latest_cursor:0})
    await store.refreshPendingApprovals(true)
    expect(store.getState()).toMatchObject({connection:'unauthorized', approvalsError:null})
    expect(store.getState().pendingApprovals.size).toBe(0)
  })

  it.each(['success', 'failure', 'in flight'] as const)(
    'gates the event cursor on a newer approval check (%s)', async newest => {
      const core = new FakeCore()
      const old = makeApproval('ap_old')
      const fresh = makeApproval('ap_fresh')
      const sessionRead = deferred<FakeReply>()
      const sessionEntered = deferred<void>()
      const firstRead = deferred<FakeReply>()
      const newerRead = deferred<FakeReply>()
      const failed = {status:500, body:{error:{code:'internal'}}}
      core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[], pending_approvals:[old]}}))
      core.on('/v1/sessions/ses_9', () => {
        sessionEntered.resolve()
        return sessionRead.promise
      })
      core.on('/v1/events', () => ({body:{latest_cursor:2, has_more:false, events:[
        makeEvent(1, 'session.created', 'session', 'ses_9', {}),
        makeEvent(2, 'approval.resolved', 'approval', old.approval_id, {}),
      ]}}))
      core.on('/v1/approvals', () => core.count('/v1/approvals') === 1 ? firstRead.promise : newerRead.promise)
      const store = makeStore(core)
      await store.start()
      const socket = lastSocket()
      socket.serverSend({type:'hello', latest_cursor:0})
      socket.serverSend({type:'cursor', latest_cursor:2})
      await sessionEntered.promise

      // The page is still waiting for its session projection when the first read settles.
      firstRead.resolve(newest === 'success' ? failed : {body:{approvals:[old]}})
      await idle()
      const newer = store.refreshPendingApprovals(true).catch(() => {})
      if (newest !== 'in flight') {
        newerRead.resolve(newest === 'success' ? {body:{approvals:[fresh]}} : failed)
        await newer
      }
      expect(store.getState().cursor).toBe(0)

      sessionRead.resolve({body:{session:makeSession('ses_9')}})
      await idle()
      if (newest === 'failure') {
        expect(store.getState()).toMatchObject({
          connection:'live', cursor:0, approvalsChecking:true, approvalsError:'审批状态核对失败，请重试',
        })
        expect(store.getState().sessions.has('ses_9')).toBe(false)
        expect(store.getState().pendingApprovals.get(old.approval_id)).toEqual(old)
        core.on('/v1/approvals', () => ({body:{approvals:[fresh]}}))
        await store.refreshPendingApprovals(true)
        expect(core.count('/v1/approvals')).toBe(3)
      } else if (newest === 'in flight') {
        expect(store.getState().cursor).toBe(0)
        expect(store.getState().approvalsChecking).toBe(true)
        newerRead.resolve({body:{approvals:[fresh]}})
        await newer
        await idle()
      }
      expect(store.getState()).toMatchObject({cursor:2, approvalsChecking:false, approvalsError:null})
      expect([...store.getState().pendingApprovals.keys()]).toEqual(['ap_fresh'])
      expect(store.getState().sessions.has('ses_9')).toBe(true)
    },
  )

  it('checks approvals again when a local invalidation overtakes a blocked page retry', async () => {
    const core = new FakeCore()
    const old = makeApproval('ap_old')
    const retryRead = deferred<FakeReply>()
    const retryEntered = deferred<void>()
    core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[], pending_approvals:[old]}}))
    core.on('/v1/events', () => ({body:{latest_cursor:1, has_more:false, events:[
      makeEvent(1, 'approval.resolved', 'approval', old.approval_id, {}),
    ]}}))
    core.on('/v1/approvals', () => ({status:500, body:{error:{code:'internal'}}}))
    const store = makeStore(core)
    await store.start()
    const socket = lastSocket()
    socket.serverSend({type:'hello', latest_cursor:0})
    socket.serverSend({type:'cursor', latest_cursor:1})
    await idle()
    expect(store.getState()).toMatchObject({cursor:0, approvalsError:'审批状态核对失败，请重试'})

    core.on('/v1/approvals', () => {
      if (core.count('/v1/approvals') !== 2) return {body:{approvals:[]}}
      retryEntered.resolve()
      return retryRead.promise
    })
    const retry = store.refreshPendingApprovals(true)
    await retryEntered.promise
    const local = store.refreshPendingApprovals(true)
    retryRead.resolve({body:{approvals:[old]}})
    await Promise.all([retry, local])

    expect(core.count('/v1/approvals')).toBe(3)
    expect(store.getState()).toMatchObject({cursor:1, approvalsChecking:false, approvalsError:null})
    expect(store.getState().pendingApprovals.size).toBe(0)
  })

  it('ignores an approval read that settles after switching generation', async () => {
    const core = new FakeCore()
    const read = deferred<FakeReply>()
    core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[], pending_approvals:[makeApproval()]}}))
    core.on('/v1/approvals', () => read.promise)
    const store = makeStore(core)
    await store.start()
    const stale = store.refreshPendingApprovals(true)
    expect(store.getState().approvalsChecking).toBe(true)
    store.stop()
    core.on('/v1/snapshot', () => ({body:{cursor:8, workflow_runs:[], pending_approvals:[makeApproval('ap_current')]}}))
    await store.start()
    lastSocket().serverSend({type:'hello', latest_cursor:8})
    read.resolve({status:500, body:{error:{code:'internal'}}})
    await stale
    expect(store.getState()).toMatchObject({connection:'live', cursor:8, approvalsChecking:false, approvalsError:null})
    expect([...store.getState().pendingApprovals.keys()]).toEqual(['ap_current'])
  })

  it('withholds pending approvals before an interleaved page dependency completes', async () => {
    const core = new FakeCore()
    const resolved = makeApproval('ap_resolved')
    const requested = makeApproval('ap_new')
    core.on('/v1/snapshot', () => ({body:{cursor:0, workflow_runs:[makeRun()], pending_approvals:[resolved]}}))
    core.on('/v1/events', () => ({body:{latest_cursor:4, has_more:false, events:[
      makeEvent(1, 'session.created', 'session', 'ses_9', {}),
      makeEvent(2, 'approval.resolved', 'approval', 'ap_resolved', {}),
      makeEvent(3, 'approval.requested', 'approval', 'ap_new', {}),
      makeEvent(4, 'grant.revoked', 'grant', 'grant_1', {}),
    ]}}))
    let session!: (reply: FakeReply) => void
    let approvals!: (reply: FakeReply) => void
    core.on('/v1/sessions/ses_9', () => new Promise(resolve => {session = resolve}))
    core.on('/v1/approvals', () => new Promise(resolve => {approvals = resolve}))
    const store = makeStore(core)
    await store.start()
    lastSocket().serverSend({type:'cursor', latest_cursor:4})
    await flush()
    expect(store.getState().pendingApprovals.has('ap_resolved')).toBe(true)
    expect(store.getState().approvalsChecking).toBe(true)
    expect(store.getState().cursor).toBe(0)
    session({body:{session:makeSession('ses_9')}})
    await flush()
    expect(store.getState().cursor).toBe(0)
    approvals({body:{approvals:[requested]}})
    await flush()
    expect(store.getState().cursor).toBe(4)
    expect(store.getState().approvalsChecking).toBe(false)
    expect([...store.getState().pendingApprovals.keys()]).toEqual(['ap_new'])
    expect(core.count('/v1/approvals')).toBe(1)
    store.stop()
  })

  it('merges local and remote acceptance updates into the same versioned task row', async () => {
    const core = new FakeCore()
    let latest = makeTask({status: 'ready_for_acceptance', row_version: 2})
    let events: EventWire[] = []
    core.on('/v1/snapshot', () => ({body: {cursor: 0, workflow_runs: [], pending_approvals: []}}))
    core.on('/v1/tasks/task_1', () => ({body: {task: latest}}))
    core.on('/v1/events', url => ({
      body: {events: events.filter(event => event.cursor > Number(url.searchParams.get('after'))),
        latest_cursor: events.at(-1)?.cursor ?? 0, has_more: false},
    }))
    const store = makeStore(core)
    await store.start()
    const changes: Array<TaskRunWire['status'] | undefined> = []
    store.subscribe(() => changes.push(store.getState().tasks.get('task_1')?.status))
    store.rememberTask(latest)
    latest = makeTask({status: 'open', row_version: 3})
    events = [makeEvent(1, 'task.resumed', 'task', 'task_1', {status: 'open', row_version: 3})]
    lastSocket().serverSend({type: 'cursor', latest_cursor: 1})
    await flush()
    expect(store.getState().tasks.get('task_1')).toEqual(latest)
    const accepted = makeTask({status: 'accepted', row_version: 4})
    store.rememberTask(accepted)
    store.rememberTask(latest)
    events.push(makeEvent(2, 'task.accepted', 'task', 'task_1', {status: 'accepted', row_version: 4}))
    lastSocket().serverSend({type: 'cursor', latest_cursor: 2})
    await flush()
    expect(store.getState().tasks.get('task_1')).toBe(accepted)
    expect(core.count('/v1/tasks/task_1')).toBe(1)
    expect(changes).toEqual(expect.arrayContaining(['ready_for_acceptance', 'open', 'accepted']))
    store.stop()
  })

  it('drops a sleeping reconnect after stop and a fresh start', async () => {
    let resume!: () => void
    const sleeping = new Promise<void>(done => { resume = done })
    const core = new FakeCore().on('/v1/snapshot', () => ({
      body: { cursor: core.count('/v1/snapshot'), workflow_runs: [], pending_approvals: [] },
    }))
    const store = makeStore(core, { sleep: () => sleeping })
    await store.start()
    lastSocket().serverClose()
    expect(store.getState().connection).toBe('reconnecting')
    store.stop()
    await store.start()
    resume()
    for (let index = 0; index < 10; index++) await Promise.resolve()
    expect(core.count('/v1/snapshot')).toBe(2)
    expect(store.getState().cursor).toBe(2)
    expect(FakeWebSocket.instances).toHaveLength(2)
    store.stop()
  })

  it('does not publish an old detail response after stop and a fresh start', async () => {
    let resolve!: (value: FakeReply) => void
    let requested!: () => void
    const reached = new Promise<void>(done => { requested = done })
    const detail = new Promise<FakeReply>(done => { resolve = done })
    const core = new FakeCore()
      .on('/v1/snapshot', () => ({ body: { cursor: 0, workflow_runs: [], pending_approvals: [] } }))
      .on('/v1/events', () => ({ body: {
        events: [makeEvent(1, 'session.created', 'session', 'ses_old', {})], latest_cursor: 1, has_more: false,
      } }))
      .on('/v1/sessions/ses_old', () => { requested(); return detail })
    const store = makeStore(core)
    await store.start()
    lastSocket().serverSend({ type: 'cursor', latest_cursor: 1 })
    await reached
    store.stop()
    core.on('/v1/snapshot', () => ({ body: { cursor: 8, workflow_runs: [], pending_approvals: [] } }))
    await store.start()
    resolve({ body: { session: makeSession('ses_old') } })
    // Finish the old fetch/json continuation without relying on a clock delay.
    for (let index = 0; index < 20; index++) await Promise.resolve()
    expect(store.getState().cursor).toBe(8)
    expect(store.getState().sessions.has('ses_old')).toBe(false)
    expect(FakeWebSocket.instances).toHaveLength(2)
    expect(FakeWebSocket.instances[0].closed).toBe(true)
    store.stop()
  })

  it('boots from a snapshot: anchors the cursor, populates runs/approvals, goes live on hello', async () => {
    const core = new FakeCore()
    core
      .on('/v1/snapshot', () => ({
        body: { cursor: 5, workflow_runs: [makeRun()], pending_approvals: [makeApproval()] },
      }))
      .on('/v1/sessions', () => ({ body: { sessions: [makeSession()], next_cursor: null } }))
    const store = makeStore(core)

    await store.start()

    const state = store.getState()
    expect(state.connection).toBe('connecting')
    expect(state.cursor).toBe(5)
    expect(state.workflowRuns.get('wrun_1')?.run.status).toBe('queued')
    expect(state.workflowRuns.get('wrun_1')?.view).toBeNull()
    expect(state.pendingApprovals.get('ap_1')?.tool_name).toBe('shell')
    expect(state.sessions.get('ses_1')?.lifecycle).toBe('active')
    expect(core.urls).toContain('/v1/sessions?limit=100')

    expect(FakeWebSocket.instances).toHaveLength(1)
    expect(lastSocket().url).toBe('/v1/events/stream?token=tok')

    lastSocket().serverSend({ type: 'hello', latest_cursor: 5 })
    await flush()
    expect(store.getState().connection).toBe('live')
  })

  it('opens the event stream without a token for the local GUI', async () => {
    const core = new FakeCore()
    core
      .on('/v1/snapshot', () => ({
        body: { cursor: 0, workflow_runs: [], pending_approvals: [] },
      }))
      .on('/v1/sessions', () => ({ body: { sessions: [], next_cursor: null } }))
    const store = makeStore(core, { token: '' })

    await store.start()

    expect(lastSocket().url).toBe('/v1/events/stream')
  })

  it('pulls on a cursor hint and applies events in order, tolerating cursor gaps', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({
      body: { cursor: 0, workflow_runs: [makeRun()], pending_approvals: [] },
    }))
    // First event jumps to cursor 5: pages are authoritative, gaps are fine.
    core.on('/v1/events', () => ({
      body: {
        events: [
          makeEvent(5, 'session.created', 'session', 'ses_9', {
            lifecycle: 'active',
            health: 'ok',
          }),
          makeEvent(6, 'workflow_run.status_changed', 'workflow_run', 'wrun_1', {
            status: 'running',
            pause_requested: false,
            result_status: null,
            pending_terminal_intent: null,
            row_version: 2,
          }),
          makeEvent(7, 'learning.review_requested', 'learning_review', 'review_1', {}),
        ],
        latest_cursor: 7,
        has_more: false,
      },
    }))
    let statusWhenSessionFetched: string | undefined
    core.on('/v1/sessions/ses_9', () => {
      statusWhenSessionFetched = store.getState().workflowRuns.get('wrun_1')?.run.status
      return { body: { session: makeSession('ses_9') } }
    })
    let directoryReads = 0
    const store = makeStore(core, {extra:{refreshDirectory: async () => {directoryReads++}}})
    await store.start()

    lastSocket().serverSend({ type: 'hello', latest_cursor: 7 })
    await flush()

    const state = store.getState()
    // Ordering proof: the session fetch ran before the status patch landed.
    expect(statusWhenSessionFetched).toBe('queued')
    expect(state.sessions.get('ses_9')?.health).toBe('ok')
    expect(state.workflowRuns.get('wrun_1')?.run.status).toBe('running')
    expect(state.workflowRuns.get('wrun_1')?.run.row_version).toBe(2)
    expect(directoryReads).toBe(2)
    expect(state.cursor).toBe(7)
    expect(state.lastEventAt).toBe('2026-09-03T00:00:07Z')
    expect(state.connection).toBe('live')
  })

  it('drains every page of a has_more sequence before going live', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({
      body: { cursor: 0, workflow_runs: [makeRun()], pending_approvals: [] },
    }))
    let connectionDuringSecondPage: string | undefined
    core.on('/v1/events', (url) => {
      const after = Number(url.searchParams.get('after'))
      if (after === 0) {
        return {
          body: {
            events: [
              makeEvent(1, 'workflow_run.status_changed', 'workflow_run', 'wrun_1', {
                status: 'running',
                row_version: 2,
              }),
            ],
            latest_cursor: 2,
            has_more: true,
          },
        }
      }
      connectionDuringSecondPage = store.getState().connection
      return {
        body: {
          events: [
            makeEvent(2, 'workflow_run.status_changed', 'workflow_run', 'wrun_1', {
              status: 'completed',
              result_status: 'succeeded',
              row_version: 3,
            }),
          ],
          latest_cursor: 2,
          has_more: false,
        },
      }
    })
    const store = makeStore(core)
    await store.start()

    lastSocket().serverSend({ type: 'cursor', latest_cursor: 2 })
    await flush()

    const state = store.getState()
    expect(core.count('/v1/events')).toBe(2)
    expect(core.urls).toContain('/v1/events?after=0&limit=100')
    expect(core.urls).toContain('/v1/events?after=1&limit=100')
    expect(connectionDuringSecondPage).toBe('connecting')
    expect(state.workflowRuns.get('wrun_1')?.run.status).toBe('completed')
    expect(state.workflowRuns.get('wrun_1')?.run.result_status).toBe('succeeded')
    expect(state.cursor).toBe(2)
    expect(state.connection).toBe('live')
  })

  it('deduplicates repeated delivery by event_id while still advancing the cursor', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({ body: { cursor: 0, workflow_runs: [], pending_approvals: [] } }))
    core.on('/v1/events', () => ({
      body: {
        events: [
          makeEvent(1, 'task.created', 'task', 'task_1', { status: 'open', row_version: 1 }, 'evt_dup'),
          makeEvent(2, 'task.created', 'task', 'task_1', { status: 'open', row_version: 1 }, 'evt_dup'),
        ],
        latest_cursor: 2,
        has_more: false,
      },
    }))
    core.on('/v1/tasks/task_1', () => ({ body: { task: makeTask() } }))
    const store = makeStore(core)
    await store.start()

    lastSocket().serverSend({ type: 'hello', latest_cursor: 2 })
    await flush()

    expect(core.count('/v1/tasks/task_1')).toBe(1)
    expect(store.getState().tasks.size).toBe(1)
    expect(store.getState().tasks.get('task_1')?.status).toBe('open')
    expect(store.getState().cursor).toBe(2)
  })

  it('fetches run views on workflow_run.created, patches node statuses, refetches unknown runs', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({ body: { cursor: 0, workflow_runs: [], pending_approvals: [] } }))
    core.on('/v1/events', () => ({
      body: {
        events: [
          makeEvent(1, 'workflow_run.created', 'workflow_run', 'wrun_1', {
            workflow_revision_id: 'wrev_1',
            run_relation: 'initial',
            parent_run_id: null,
            relation: 'start',
          }),
          makeEvent(2, 'workflow_node.status_changed', 'workflow_node', 'nrun_1', {
            workflow_run_id: 'wrun_1',
            node_id: 'plan',
            status: 'running',
            row_version: 2,
          }),
          makeEvent(3, 'workflow_node.status_changed', 'workflow_node', 'nrun_9', {
            workflow_run_id: 'wrun_9',
            node_id: 'build',
            status: 'running',
            row_version: 1,
          }),
        ],
        latest_cursor: 3,
        has_more: false,
      },
    }))
    core.on('/v1/workflow-runs/wrun_1', () => ({
      body: { view: makeRunView(makeRun({ status: 'running', row_version: 2 }), [makeNodeView()]) },
    }))
    core.on('/v1/workflow-runs/wrun_9', () => ({
      body: {
        view: makeRunView(makeRun({ workflow_run_id: 'wrun_9', status: 'running' }), [
          makeNodeView({ node_run_id: 'nrun_9', workflow_run_id: 'wrun_9', node_id: 'build' }),
        ]),
      },
    }))
    const store = makeStore(core)
    await store.start()

    lastSocket().serverSend({ type: 'hello', latest_cursor: 3 })
    await flush()

    const state = store.getState()
    // workflow_run.created loaded the full view (payload carries lineage facts only).
    const projection = state.workflowRuns.get('wrun_1')
    expect(core.count('/v1/workflow-runs/wrun_1')).toBe(1)
    expect(projection?.view?.run.status).toBe('running')
    // The node event patched the node inside the loaded view in place.
    expect(projection?.view?.nodes[0]?.node.status).toBe('running')
    expect(projection?.view?.nodes[0]?.node.row_version).toBe(2)
    expect(projection?.run).toBe(projection?.view?.run)
    // A node event for an unknown run triggered a full run-view refetch.
    expect(core.count('/v1/workflow-runs/wrun_9')).toBe(1)
    expect(state.workflowRuns.get('wrun_9')?.view?.nodes[0]?.node.node_id).toBe('build')
  })

  it('tracks a node event even when the snapshot only includes a run summary', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({
      body: { cursor: 0, workflow_runs: [makeRun()], pending_approvals: [] },
    }))
    core.on('/v1/events', () => ({
      body: {
        events: [makeEvent(1, 'workflow_node.status_changed', 'workflow_node', 'nrun_1', {
          workflow_run_id: 'wrun_1', status: 'running', row_version: 2,
        })],
        latest_cursor: 1,
        has_more: false,
      },
    }))
    const store = makeStore(core)
    await store.start()
    lastSocket().serverSend({ type: 'hello', latest_cursor: 1 })
    await flush()
    expect(store.getState().workflowRuns.get('wrun_1')).toMatchObject({
      run: { row_version: makeRun().row_version }, view: null, nodeEventSeq: 1,
    })
    expect(core.count('/v1/workflow-runs/wrun_1')).toBe(0)
  })

  it('refreshes pending approvals when approval.requested arrives', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({ body: { cursor: 0, workflow_runs: [], pending_approvals: [] } }))
    core.on('/v1/events', () => ({
      body: {
        events: [
          makeEvent(1, 'approval.requested', 'approval', 'ap_1', {
            effect: 'workspace_write',
            reason_codes: ['write'],
            preview_line_count: 1,
          }),
        ],
        latest_cursor: 1,
        has_more: false,
      },
    }))
    core.on('/v1/approvals', () => ({ body: { approvals: [makeApproval()] } }))
    const store = makeStore(core)
    await store.start()

    lastSocket().serverSend({ type: 'hello', latest_cursor: 1 })
    await flush()

    expect(core.urls).toContain('/v1/approvals?pending=true')
    expect(store.getState().pendingApprovals.get('ap_1')?.resolution).toBe('pending')
  })

  it('refreshes approvals when an owner changes without an individual decision event', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({
      body: { cursor: 0, workflow_runs: [makeRun()], pending_approvals: [makeApproval()] },
    }))
    // Owner settlement can close the execution without an approval decision.
    core.on('/v1/approvals', () => ({ body: { approvals: [] } }))
    core.on('/v1/events', () => ({
      body: {
        events: [
          makeEvent(1, 'workflow_run.status_changed', 'workflow_run', 'wrun_1', {
            status: 'running',
            row_version: 2,
          }),
        ],
        latest_cursor: 1,
        has_more: false,
      },
    }))
    const store = makeStore(core)
    await store.start()
    expect(store.getState().pendingApprovals.size).toBe(1)

    lastSocket().serverSend({ type: 'cursor', latest_cursor: 1 })
    await flush()

    expect(core.urls).toContain('/v1/approvals?pending=true')
    expect(store.getState().pendingApprovals.size).toBe(0)
    expect(store.getState().connection).toBe('live')
  })

  it('drops a stale approvals response overtaken by a newer refresh', async () => {
    const core = new FakeCore()
    const pending: Array<(reply: { body: unknown }) => void> = []
    core.on('/v1/approvals', () => new Promise<{ body: unknown }>(resolve => { pending.push(resolve) }))
    const store = makeStore(core)
    const first = store.refreshPendingApprovals()
    const second = store.refreshPendingApprovals()
    expect(pending).toHaveLength(1)
    pending[0]({ body: { approvals: [makeApproval('ap_stale')] } })
    await flush()
    expect(store.getState().pendingApprovals.has('ap_stale')).toBe(false)
    expect(pending).toHaveLength(2)
    pending[1]({ body: { approvals: [makeApproval('ap_new')] } })
    await Promise.all([first, second])
    expect(store.getState().pendingApprovals.has('ap_new')).toBe(true)
    expect(store.getState().pendingApprovals.has('ap_stale')).toBe(false)
  })

  it('resyncs from scratch after a forced close: no lost and no duplicated state', async () => {
    const core = new FakeCore()
    let serverEpoch = 1
    core.on('/v1/snapshot', () =>
      serverEpoch === 1
        ? {
            body: {
              cursor: 2,
              workflow_runs: [makeRun({ status: 'running', row_version: 1 })],
              pending_approvals: [makeApproval()],
            },
          }
        : {
            body: {
              cursor: 3,
              workflow_runs: [
                makeRun({ status: 'completed', row_version: 2, result_status: 'succeeded' }),
              ],
              pending_approvals: [],
            },
          },
    )
    core.on('/v1/sessions', () => ({ body: { sessions: [makeSession()], next_cursor: null } }))
    core.on('/v1/events', (url) => {
      const after = Number(url.searchParams.get('after'))
      if (after === 3) {
        return {
          body: {
            events: [
              makeEvent(4, 'session.created', 'session', 'ses_2', {
                lifecycle: 'active',
                health: 'ok',
              }),
            ],
            latest_cursor: 4,
            has_more: false,
          },
        }
      }
      return { body: { events: [], latest_cursor: 3, has_more: false } }
    })
    core.on('/v1/sessions/ses_2', () => ({ body: { session: makeSession('ses_2') } }))
    const store = makeStore(core)
    const connections: string[] = []
    store.subscribe(() => connections.push(store.getState().connection))
    await store.start()
    lastSocket().serverSend({ type: 'hello', latest_cursor: 2 })
    await flush()
    expect(store.getState().connection).toBe('live')

    // The socket dies while cursor 3 lands unseen; epoch 2 is the new truth.
    serverEpoch = 2
    lastSocket().serverClose()
    await flush()

    expect(store.getState().connection).toBe('reconnecting')
    lastSocket().serverSend({ type: 'hello', latest_cursor: 4 })
    await flush()
    const state = store.getState()
    expect(connections).toContain('reconnecting')
    expect(connections.at(-1)).toBe('live')
    expect(FakeWebSocket.instances).toHaveLength(2)
    expect(core.count('/v1/snapshot')).toBe(2)
    // Final projection equals a from-scratch snapshot at epoch 2, plus the
    // durable remainder pulled after the new anchor.
    expect(state.workflowRuns.size).toBe(1)
    expect(state.workflowRuns.get('wrun_1')?.run).toEqual(
      makeRun({ status: 'completed', row_version: 2, result_status: 'succeeded' }),
    )
    expect(state.pendingApprovals.size).toBe(0)
    expect(state.sessions.get('ses_1')?.lifecycle).toBe('active')
    expect(state.sessions.get('ses_2')?.lifecycle).toBe('active')
    expect(state.cursor).toBe(4)
  })

  it('backs off exponentially, goes offline after repeated failures, and recovers on manual retry', async () => {
    const core = new FakeCore()
    let up = false
    core.on('/v1/snapshot', () => {
      if (!up) throw new TypeError('network down')
      return { body: { cursor: 0, workflow_runs: [], pending_approvals: [] } }
    })
    const sleeps: number[] = []
    const sleep: Sleep = async (ms) => {
      sleeps.push(ms)
    }
    const store = makeStore(core, { sleep })

    await store.start()
    await flush()

    expect(store.getState().connection).toBe('offline')
    expect(sleeps).toEqual([1000, 2000, 4000, 8000, 15000])
    expect(core.count('/v1/snapshot')).toBe(6) // boot + 5 reconnect attempts
    expect(FakeWebSocket.instances).toHaveLength(0)

    up = true
    store.retry()
    await flush()

    expect(store.getState().connection).toBe('reconnecting')
    lastSocket().serverSend({ type: 'hello', latest_cursor: 0 })
    expect(store.getState().connection).toBe('live')
    expect(FakeWebSocket.instances).toHaveLength(1)
    expect(store.getState().cursor).toBe(0)
  })

  it('does not reset the retry budget on successful HTTP snapshots alone', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({body: {cursor: 0, workflow_runs: [], pending_approvals: []}}))
    const waits: number[] = []
    const store = makeStore(core, {sleep: async ms => {waits.push(ms)}, maxReconnectAttempts: 2})
    await store.start()
    for (let attempt = 0; attempt < 3; attempt++) {
      lastSocket().serverClose()
      await flush()
    }
    expect(waits).toEqual([1000, 2000])
    expect(FakeWebSocket.instances).toHaveLength(3)
    expect(store.getState().connection).toBe('offline')
  })

  it('classifies an invalid session token without retrying or opening a websocket', async () => {
    const core = new FakeCore()
    core.on('/v1/snapshot', () => ({
      status: 401,
      body: { error: { code: 'unauthorized', message: 'invalid session token' } },
    }))
    const sleeps: number[] = []
    const store = makeStore(core, {
      sleep: async (ms) => {
        sleeps.push(ms)
      },
    })

    await store.start()
    await flush()

    expect(store.getState().connection).toBe('unauthorized')
    expect(core.count('/v1/snapshot')).toBe(1)
    expect(sleeps).toEqual([])
    expect(FakeWebSocket.instances).toHaveLength(0)
  })

  it('drops stale allowed_actions when workflow_run.status_changed patches run state', async () => {
    const core = new FakeCore()
    const run = {
      ...makeRun(),
      status: 'running' as const,
      allowed_actions: ['pause', 'cancel'] as const,
      unavailable_actions: { resume: '仅已暂停的运行可恢复' },
    }
    core.on('/v1/snapshot', () => ({
      body: { cursor: 1, workflow_runs: [run], pending_approvals: [] },
    }))
    core.on('/v1/events', () => ({
      body: {
        events: [
          makeEvent(2, 'workflow_run.status_changed', 'workflow_run', 'wrun_1', {
            status: 'paused',
            pause_requested: true,
            row_version: 2,
          }),
        ],
        latest_cursor: 2,
        has_more: false,
      },
    }))
    const store = makeStore(core)
    await store.start()
    lastSocket().serverSend({ type: 'hello', latest_cursor: 2 })
    await flush()
    const updated = store.getState().workflowRuns.get('wrun_1')?.run
    expect(updated?.status).toBe('paused')
    expect(updated?.row_version).toBe(2)
    expect(updated?.allowed_actions).toBeUndefined()
    expect(updated?.unavailable_actions).toBeUndefined()
  })
})
