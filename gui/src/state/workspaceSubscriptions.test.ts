import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiClient, ApiError } from '../api/client'
import { ActivityStore, type ActivitySocket } from './activity'
import { ChatStore, type ChatSocket } from './chat'
import { SyncStore, type WebSocketLike } from './sync'
import {
  SUBSCRIPTION_BUSY_MESSAGE,
  WorkspaceSubscriptionCoordinator,
  isSubscriptionOnlyBusy,
  type ManagedSubscriptionStore,
} from './workspaceSubscriptions'

function makeAsyncSocket(options: {
  readyState?: number
  autoClose?: boolean
  useAddEventListenerOnly?: boolean
  throwOnClose?: boolean
} = {}) {
  const {
    readyState = 1,
    autoClose = false,
    useAddEventListenerOnly = false,
    throwOnClose = false,
  } = options
  const closeListeners = new Set<() => void>()
  const socket: ChatSocket & ActivitySocket & WebSocketLike & {
    readyState: number
    sent: string[]
    closedCalled: boolean
    emitClose: () => void
  } = {
    readyState,
    onopen: null,
    onmessage: null,
    onclose: null,
    sent: [],
    closedCalled: false,
    addEventListener(type: 'close', listener: () => void) {
      if (type === 'close') closeListeners.add(listener)
    },
    removeEventListener(type: 'close', listener: () => void) {
      if (type === 'close') closeListeners.delete(listener)
    },
    send(text: string) {
      this.sent.push(text)
    },
    close() {
      this.closedCalled = true
      if (throwOnClose) throw new Error('close failed')
      if (autoClose) {
        this.readyState = 3
        this.emitClose()
      }
    },
    emitClose() {
      this.readyState = 3
      if (!useAddEventListenerOnly) {
        this.onclose?.()
      }
      for (const listener of [...closeListeners]) listener()
    },
  }
  return socket
}

describe('ApiClient Stage 2 Batch 2 extensions', () => {
  it('extracts plain-object error.details into ApiError and ignores non-object details', async () => {
    const busyFetch: typeof fetch = async () =>
      new Response(
        JSON.stringify({
          error: {
            code: 'busy',
            message: 'workspace busy',
            details: { reasons: [{ code: 'chat_subscription', count: 1 }] },
          },
        }),
        { status: 503 },
      )
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl: busyFetch })
    const err = await client.manageWorkspace('ws_1', 'relink', {
      command_id: 'cmd_1',
      expected_revision: 2,
      path: '/tmp/new',
    }).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect((err as ApiError).details).toEqual({
      reasons: [{ code: 'chat_subscription', count: 1 }],
    })

    const arrayDetailsFetch: typeof fetch = async () =>
      new Response(
        JSON.stringify({
          error: { code: 'busy', message: 'busy', details: ['not-a-record'] },
        }),
        { status: 503 },
      )
    const client2 = new ApiClient({ baseUrl: '', token: 't', fetchImpl: arrayDetailsFetch })
    const err2 = await client2.workspaces().catch((e: unknown) => e)
    expect((err2 as ApiError).details).toBeNull()
  })

  it('calls resolveWorkspace, workspaceCommandReceipt, and passes expected_* fields', async () => {
    const requests: Array<{ url: string; method: string; body: unknown }> = []
    const fetchImpl: typeof fetch = async (input, init) => {
      requests.push({
        url: String(input),
        method: init?.method ?? 'GET',
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      })
      return new Response(JSON.stringify({ ok: true }), { status: 200 })
    }
    const client = new ApiClient({
      baseUrl: '',
      token: 't',
      workspaceId: 'ws_active',
      fetchImpl,
    })

    await client.resolveWorkspace({ action: 'open', path: '/tmp/repo' })
    await client.workspaceCommandReceipt({
      receipt_owner_id: 'ws_default',
      command_id: 'cmd_r1',
      operation: 'register_workspace',
      workspace_id: null,
      payload: { path: '/tmp/repo' },
    })
    await client.registerWorkspace({
      command_id: 'cmd_reg',
      action: 'open',
      path: '/tmp/repo',
      expected_revision: 3,
      expected_root: '/tmp/repo',
      expected_workspace_id: 'ws_1',
      expected_outcome: 'reuse_existing',
      expected_directory_token: 'tok_1',
    })
    await client.manageWorkspace('ws_1', 'relink', {
      command_id: 'cmd_rel',
      expected_revision: 4,
      path: '/tmp/repo2',
      expected_old_path: '/tmp/repo',
      expected_root: '/tmp/repo2',
      expected_directory_token: 'tok_2',
    })

    expect(requests[0]).toEqual({
      url: '/v1/workspaces/resolve',
      method: 'POST',
      body: { action: 'open', path: '/tmp/repo' },
    })
    expect(requests[1]).toEqual({
      url: '/v1/workspaces/command-receipt',
      method: 'POST',
      body: {
        receipt_owner_id: 'ws_default',
        command_id: 'cmd_r1',
        operation: 'register_workspace',
        workspace_id: null,
        payload: { path: '/tmp/repo' },
      },
    })
    expect(requests[2].body).toMatchObject({
      expected_revision: 3,
      expected_root: '/tmp/repo',
      expected_workspace_id: 'ws_1',
      expected_outcome: 'reuse_existing',
      expected_directory_token: 'tok_1',
    })
    expect(requests[3].body).toMatchObject({
      expected_old_path: '/tmp/repo',
      expected_root: '/tmp/repo2',
      expected_directory_token: 'tok_2',
    })
  })
})

describe('Store pauseForManagement / resumeAfterManagement / ActivityStore.retry', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('SyncStore pauses cleanly, awaits active socket close, cancels reconnect, and resumes', async () => {
    vi.useFakeTimers()
    const sockets: ReturnType<typeof makeAsyncSocket>[] = []
    const client = {
      scopePath: (p: string) => p,
      snapshot: vi.fn().mockResolvedValue({
        cursor: 1,
        workflow_runs: [],
        pending_approvals: [],
      }),
      listSessions: vi.fn().mockResolvedValue({ sessions: [], next_cursor: null }),
      events: vi.fn().mockResolvedValue({ events: [], latest_cursor: 1, has_more: false }),
      listApprovals: vi.fn().mockResolvedValue([]),
    } as unknown as ApiClient
    const store = new SyncStore({
      client,
      token: 't',
      wsFactory: () => {
        const s = makeAsyncSocket({ readyState: 1 })
        sockets.push(s)
        return s
      },
    })

    await store.start()
    expect(sockets).toHaveLength(1)
    const first = sockets[0]

    const pausePromise = store.pauseForManagement(200)
    expect(first.closedCalled).toBe(true)
    expect(first.onmessage).toBeNull()
    // Calling start() while paused must NOT open a new socket.
    await store.start()
    expect(sockets).toHaveLength(1)

    first.emitClose()
    await expect(pausePromise).resolves.toEqual({ timedOut: false })

    // Resuming restarts because it was active before pause.
    store.resumeAfterManagement()
    await vi.waitFor(() => expect(sockets).toHaveLength(2))

    // Timeout case: socket never emits close.
    const second = sockets[1]
    const timeoutPause = store.pauseForManagement(100)
    await vi.advanceTimersByTimeAsync(100)
    await expect(timeoutPause).resolves.toEqual({ timedOut: true })

    // If stop() is called while paused, resumeAfterManagement does NOT restart.
    store.stop()
    store.resumeAfterManagement()
    await Promise.resolve()
    expect(sockets).toHaveLength(2)
    expect(second.closedCalled).toBe(true)
  })

  it('ChatStore wraps close() errors, pauses on addEventListener-only sockets, and resumes', async () => {
    vi.useFakeTimers()
    const sockets: ReturnType<typeof makeAsyncSocket>[] = []
    const snap = {
      stream_epoch: 'e',
      sequence: 0,
      draft: null,
      timeline: { items: [], next_cursor: null, has_more: false, bytes: 0 },
      queue: { revision: 1, paused: false, active_agent_run_id: null, items: [] },
      event_cursor: 0,
    }
    const client = {
      chatSnapshot: vi.fn().mockResolvedValue(snap),
      chatWorkflows: vi.fn().mockResolvedValue({ items: [], next_cursor: null }),
      chatSocketUrl: () => '/stream',
    } as unknown as ApiClient

    const store = new ChatStore(client, 'ws', 's', () => {
      const s = makeAsyncSocket({ readyState: 1, useAddEventListenerOnly: true })
      sockets.push(s)
      return s
    })

    await store.start()
    expect(sockets).toHaveLength(1)

    const pausePromise = store.pauseForManagement(200)
    expect(sockets[0].closedCalled).toBe(true)
    sockets[0].emitClose()
    await expect(pausePromise).resolves.toEqual({ timedOut: false })

    // Calling retry() while paused must not open a socket until resumed.
    store.retry()
    expect(sockets).toHaveLength(1)

    store.resumeAfterManagement()
    await vi.waitFor(() => expect(sockets).toHaveLength(2))

    // Even if socket.close() throws, pauseForManagement settles cleanly without hanging.
    sockets[1].close = () => {
      throw new Error('half-open')
    }
    await expect(store.pauseForManagement(200)).resolves.toEqual({ timedOut: false })
    store.stop()
  })

  it('ActivityStore supports pause/resume, timeout, and retry() recovery from offline', async () => {
    vi.useFakeTimers()
    const sockets: ReturnType<typeof makeAsyncSocket>[] = []
    let failSnapshot = true
    const client = {
      chatActivitySnapshot: vi.fn(async () => {
        if (failSnapshot) throw new Error('down')
        return { activities: [], activity_epoch: 'e1', activity_sequence: 0 }
      }),
      chatActivities: vi.fn().mockResolvedValue({ items: [] }),
      chatSocketUrl: () => '/stream',
    } as unknown as ApiClient

    const store = new ActivityStore(client, 'ws', 's', () => {
      const s = makeAsyncSocket({ readyState: 1, autoClose: true })
      sockets.push(s)
      return s
    })

    await store.start()
    for (let i = 0; i < 5; i += 1) {
      await vi.runOnlyPendingTimersAsync()
    }
    expect(store.getState().status).toBe('offline')

    failSnapshot = false
    store.retry()
    await vi.waitFor(() => expect(sockets).toHaveLength(1))
    expect(store.getState().status).not.toBe('offline')

    await expect(store.pauseForManagement(100)).resolves.toEqual({ timedOut: false })
    store.resumeAfterManagement()
    await vi.waitFor(() => expect(sockets).toHaveLength(2))
    store.stop()
  })
})

describe('WorkspaceSubscriptionCoordinator', () => {
  function makeSpyStore(overrides: Partial<ManagedSubscriptionStore> = {}) {
    const pauseForManagement = vi.fn<ManagedSubscriptionStore['pauseForManagement']>(
      overrides.pauseForManagement ?? (async () => ({ timedOut: false })),
    )
    const resumeAfterManagement = vi.fn<ManagedSubscriptionStore['resumeAfterManagement']>(
      overrides.resumeAfterManagement ?? (() => {}),
    )
    return { pauseForManagement, resumeAfterManagement }
  }

  it('aborts without freezing or pausing stores when leave guard refuses', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const sync = makeSpyStore()
    const chat = makeSpyStore()
    const activity = makeSpyStore()
    coord.registerSync('ws_a', sync)
    coord.registerChat('ws_a', chat)
    coord.registerActivity('ws_a', activity)

    const freezeEvents: boolean[] = []
    coord.subscribeFreeze(() => freezeEvents.push(coord.isSendFrozen('ws_a')))

    const submit = vi.fn(async () => 'done')
    const reconcile = vi.fn(async () => ({ kind: 'unchanged' as const }))

    const result = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      runLeaveGuards: async () => false,
      submit,
      reconcile,
    })

    expect(result).toEqual({ status: 'cancelled' })
    expect(coord.isSendFrozen('ws_a')).toBe(false)
    expect(freezeEvents).toEqual([])
    expect(sync.pauseForManagement).not.toHaveBeenCalled()
    expect(chat.pauseForManagement).not.toHaveBeenCalled()
    expect(activity.pauseForManagement).not.toHaveBeenCalled()
    expect(submit).not.toHaveBeenCalled()
    expect(reconcile).not.toHaveBeenCalled()
  })

  it('pauses all 3 mounted stores before submit, freezes newly mounted stores, and resumes on unchanged reconcile', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const events: string[] = []
    const sync = makeSpyStore({
      pauseForManagement: async () => {
        events.push('pause:sync')
        return { timedOut: false }
      },
      resumeAfterManagement: () => events.push('resume:sync'),
    })
    const chat = makeSpyStore({
      pauseForManagement: async () => {
        events.push('pause:chat')
        return { timedOut: false }
      },
      resumeAfterManagement: () => events.push('resume:chat'),
    })
    const activity = makeSpyStore({
      pauseForManagement: async () => {
        events.push('pause:activity')
        return { timedOut: false }
      },
      resumeAfterManagement: () => events.push('resume:activity'),
    })
    const lateStore = makeSpyStore({
      pauseForManagement: async () => {
        events.push('pause:late')
        return { timedOut: false }
      },
      resumeAfterManagement: () => events.push('resume:late'),
    })

    coord.registerSync('ws_a', sync)
    coord.registerChat('ws_a', chat)
    coord.registerActivity('ws_a', activity)

    const freezeHistory: boolean[] = []
    coord.subscribeFreeze(() => freezeHistory.push(coord.isSendFrozen('ws_a')))

    const result = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      runLeaveGuards: () => true,
      submit: async () => {
        events.push('submit')
        expect(coord.isSendFrozen('ws_a')).toBe(true)
        // Store mounted while frozen must immediately pause.
        coord.registerChat('ws_a', lateStore)
        throw new ApiError(409, 'stale', 'revision changed')
      },
      reconcile: async () => {
        events.push('reconcile')
        return { kind: 'unchanged' }
      },
    })

    expect(result).toMatchObject({
      status: 'reconciled',
      outcome: { kind: 'unchanged' },
      frozen: false,
    })
    expect(freezeHistory).toEqual([true, false])
    expect(coord.isSendFrozen('ws_a')).toBe(false)
    expect(events.slice(0, 3)).toEqual(['pause:sync', 'pause:chat', 'pause:activity'])
    expect(events.slice(3)).toEqual([
      'submit',
      'pause:late',
      'reconcile',
      'resume:sync',
      'resume:chat',
      'resume:late',
      'resume:activity',
    ])
  })

  it('aborts commit and enters reconcile if ActivityStore close times out', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const sync = makeSpyStore()
    const chat = makeSpyStore()
    const activity = makeSpyStore({
      pauseForManagement: async () => ({ timedOut: true }),
    })
    coord.registerSync('ws_a', sync)
    coord.registerChat('ws_a', chat)
    coord.registerActivity('ws_a', activity)

    const submit = vi.fn(async () => 'never')
    const reconcile = vi.fn(async () => ({ kind: 'unchanged' as const }))

    const result = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      submit,
      reconcile,
    })

    expect(submit).not.toHaveBeenCalled()
    expect(reconcile).toHaveBeenCalledTimes(1)
    expect(result).toEqual({
      status: 'aborted_timeout',
      outcome: { kind: 'unchanged' },
      frozen: false,
    })
    expect(sync.resumeAfterManagement).toHaveBeenCalledTimes(1)
    expect(chat.resumeAfterManagement).toHaveBeenCalledTimes(1)
    expect(activity.resumeAfterManagement).toHaveBeenCalledTimes(1)
    expect(coord.isSendFrozen('ws_a')).toBe(false)
  })

  it('does NOT pause or freeze active workspace when managing a non-active workspace', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const activeSync = makeSpyStore()
    coord.registerSync('ws_a', activeSync)

    const runLeaveGuards = vi.fn(() => false)
    const reconcile = vi.fn(async () => ({ kind: 'unchanged' as const }))

    const ok = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_b',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      runLeaveGuards,
      submit: async () => 'ok-b',
      reconcile,
    })
    expect(ok).toEqual({ status: 'succeeded', value: 'ok-b' })
    expect(runLeaveGuards).not.toHaveBeenCalled()
    expect(activeSync.pauseForManagement).not.toHaveBeenCalled()
    expect(coord.isSendFrozen('ws_a')).toBe(false)
    expect(coord.isSendFrozen('ws_b')).toBe(false)

    // Network/uncertain failure on non-active workspace still reconciles without pausing ws_a.
    const err = new ApiError(0, 'network_error', 'offline')
    const failed = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_b',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      submit: async () => {
        throw err
      },
      reconcile,
    })
    expect(reconcile).toHaveBeenCalledTimes(1)
    expect(failed).toEqual({
      status: 'reconciled',
      error: err,
      outcome: { kind: 'unchanged' },
      frozen: false,
    })
    expect(activeSync.pauseForManagement).not.toHaveBeenCalled()
    expect(activeSync.resumeAfterManagement).not.toHaveBeenCalled()
  })

  it('retries subscription-only 503 BUSY up to 3 times and succeeds if cleared', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const sync = makeSpyStore()
    coord.registerSync('ws_a', sync)

    const busyError = new ApiError(503, 'busy', 'subs active', null, [], false, null, {
      reasons: [{ code: 'chat_subscription', count: 1 }, { code: 'event_subscription', count: 1 }],
    })
    expect(isSubscriptionOnlyBusy(busyError)).toBe(true)

    let attempts = 0
    const reconcile = vi.fn(async () => ({ kind: 'unchanged' as const }))
    const result = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      submit: async () => {
        attempts += 1
        if (attempts <= 3) throw busyError
        return 'relinked'
      },
      reconcile,
    })

    expect(attempts).toBe(4) // 1 initial + 3 retries
    expect(result).toEqual({ status: 'succeeded', value: 'relinked' })
    expect(reconcile).not.toHaveBeenCalled()
    expect(coord.isSendFrozen('ws_a')).toBe(false)
  })

  it('reports neutral message and restores local stores after 3 failed subscription-only 503 retries', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const sync = makeSpyStore()
    const chat = makeSpyStore()
    const activity = makeSpyStore()
    coord.registerSync('ws_a', sync)
    coord.registerChat('ws_a', chat)
    coord.registerActivity('ws_a', activity)

    const busyError = new ApiError(503, 'busy', 'subs active', null, [], false, null, {
      reasons: [{ code: 'chat_subscription', count: 1 }],
    })
    const onRetryHint = vi.fn()
    const reconcile = vi.fn(async () => ({ kind: 'unchanged' as const }))
    let attempts = 0

    const result = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      onRetryHint,
      submit: async () => {
        attempts += 1
        throw busyError
      },
      reconcile,
    })

    expect(attempts).toBe(4)
    expect(reconcile).not.toHaveBeenCalled()
    expect(onRetryHint).toHaveBeenCalledWith(SUBSCRIPTION_BUSY_MESSAGE)
    expect(result).toEqual({
      status: 'subscription_busy',
      message: SUBSCRIPTION_BUSY_MESSAGE,
      error: busyError,
    })
    expect(sync.resumeAfterManagement).toHaveBeenCalledTimes(1)
    expect(chat.resumeAfterManagement).toHaveBeenCalledTimes(1)
    expect(activity.resumeAfterManagement).toHaveBeenCalledTimes(1)
    expect(coord.isSendFrozen('ws_a')).toBe(false)
  })

  it('does NOT retry non-subscription 503 BUSY and goes straight to reconcile', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const sync = makeSpyStore()
    coord.registerSync('ws_a', sync)

    const mixedBusy = new ApiError(503, 'busy', 'running task + sub', null, [], false, null, {
      reasons: [{ code: 'chat_subscription', count: 1 }, { code: 'active_chat_run', count: 1 }],
    })
    expect(isSubscriptionOnlyBusy(mixedBusy)).toBe(false)

    const submit = vi.fn(async () => {
      throw mixedBusy
    })
    const reconcile = vi.fn(async () => ({ kind: 'unchanged' as const }))

    const result = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      submit,
      reconcile,
    })

    expect(submit).toHaveBeenCalledTimes(1)
    expect(reconcile).toHaveBeenCalledTimes(1)
    expect(result).toMatchObject({ status: 'reconciled', outcome: { kind: 'unchanged' }, frozen: false })
    expect(sync.resumeAfterManagement).toHaveBeenCalledTimes(1)
  })

  it('keeps frozen if reconcile fails offline and recovers via retryReconcile; skips unmounted and rebound/removed stores', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const sync = makeSpyStore()
    const unmountingChat = makeSpyStore()
    coord.registerSync('ws_a', sync)
    const unregisterChat = coord.registerChat('ws_a', unmountingChat)

    let offline = true
    const result = await coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      submit: async () => {
        // Simulate ChatStore unmounting while paused.
        unregisterChat()
        throw new ApiError(0, 'network_error', 'lost connection')
      },
      reconcile: async () => {
        if (offline) return { kind: 'failed', error: new Error('still offline') }
        return { kind: 'unchanged', instanceId: 'inst_1' }
      },
    })

    expect(result.status).toBe('reconciled')
    if (result.status !== 'reconciled') throw new Error('expected reconciled')
    expect(result.frozen).toBe(true)
    expect(coord.isSendFrozen('ws_a')).toBe(true)
    expect(sync.resumeAfterManagement).not.toHaveBeenCalled()
    expect(unmountingChat.resumeAfterManagement).not.toHaveBeenCalled()
    expect(result.retryReconcile).toBeTypeOf('function')

    offline = false
    const retried = await result.retryReconcile!()
    expect(retried).toMatchObject({
      status: 'reconciled',
      outcome: { kind: 'unchanged', instanceId: 'inst_1' },
      frozen: false,
    })
    expect(coord.isSendFrozen('ws_a')).toBe(false)
    expect(sync.resumeAfterManagement).toHaveBeenCalledTimes(1)
    expect(unmountingChat.resumeAfterManagement).not.toHaveBeenCalled()

    // Rebound or removed outcome must NOT resume old stores.
    for (const kind of ['rebound', 'removed'] as const) {
      const sync2 = makeSpyStore()
      const unreg = coord.registerSync('ws_a', sync2)
      const res = await coord.withReleasedSubscriptions({
        targetWorkspaceId: 'ws_a',
        activeWorkspaceId: 'ws_a',
        instanceId: 'inst_1',
        submit: async () => {
          throw new ApiError(0, 'network_error', 'lost')
        },
        reconcile: async () => ({ kind }),
      })
      expect(res).toMatchObject({ status: 'reconciled', outcome: { kind }, frozen: false })
      expect(sync2.resumeAfterManagement).not.toHaveBeenCalled()
      expect(coord.isSendFrozen('ws_a')).toBe(false)
      unreg()
    }
  })

  it('does not resume stale stores when active workspace switches or coordinator resets mid-flight', async () => {
    const coord = new WorkspaceSubscriptionCoordinator()
    const syncA = makeSpyStore()
    coord.registerSync('ws_a', syncA)

    let submitStarted = false
    let releaseSubmit!: () => void
    const submitGate = new Promise<string>((resolve) => {
      releaseSubmit = () => resolve('late-success')
    })

    const op = coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_a',
      activeWorkspaceId: 'ws_a',
      instanceId: 'inst_1',
      shouldResumeOnSuccess: () => true,
      submit: () => {
        submitStarted = true
        return submitGate
      },
      reconcile: async () => ({ kind: 'unchanged' }),
    })

    await vi.waitFor(() => expect(submitStarted).toBe(true))
    expect(coord.isSendFrozen('ws_a')).toBe(true)

    // User switches active workspace mid-flight while submit is pending.
    coord.setActiveWorkspace('ws_b')
    expect(coord.isSendFrozen('ws_a')).toBe(false)

    releaseSubmit()
    const res = await op
    expect(res).toEqual({ status: 'succeeded', value: 'late-success' })
    expect(syncA.resumeAfterManagement).not.toHaveBeenCalled()

    // Workspace switch while pauseForManagement is still awaiting cancels before submit.
    let releasePause!: () => void
    const slowSync = makeSpyStore({
      pauseForManagement: () =>
        new Promise((resolve) => {
          releasePause = () => resolve({ timedOut: false })
        }),
    })
    coord.registerSync('ws_b', slowSync)
    const lateSubmit = vi.fn(async () => 'never')
    const opPause = coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_b',
      activeWorkspaceId: 'ws_b',
      instanceId: 'inst_1',
      submit: lateSubmit,
      reconcile: async () => ({ kind: 'unchanged' }),
    })
    await vi.waitFor(() => expect(coord.isSendFrozen('ws_b')).toBe(true))
    coord.setActiveWorkspace('ws_c')
    releasePause()
    expect(await opPause).toEqual({ status: 'cancelled' })
    expect(lateSubmit).not.toHaveBeenCalled()
    expect(slowSync.resumeAfterManagement).not.toHaveBeenCalled()

    // Also verify reset() mid-flight during reconcile prevents resurrection.
    const syncC = makeSpyStore()
    coord.registerSync('ws_c', syncC)
    let reconcileStarted = false
    let releaseReconcile!: () => void
    const op2 = coord.withReleasedSubscriptions({
      targetWorkspaceId: 'ws_c',
      activeWorkspaceId: 'ws_c',
      instanceId: 'inst_1',
      submit: async () => {
        throw new Error('err')
      },
      reconcile: () => {
        reconcileStarted = true
        return new Promise((resolve) => {
          releaseReconcile = () => resolve({ kind: 'unchanged' })
        })
      },
    })
    await vi.waitFor(() => expect(reconcileStarted).toBe(true))
    expect(coord.isSendFrozen('ws_c')).toBe(true)
    coord.reset()
    expect(coord.isSendFrozen('ws_c')).toBe(false)
    releaseReconcile()
    await op2
    expect(syncC.resumeAfterManagement).not.toHaveBeenCalled()
  })
})
