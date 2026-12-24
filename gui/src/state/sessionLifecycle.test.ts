import { describe, expect, it, vi } from 'vitest'
import { ApiClient, ApiError } from '../api/client'
import type { SessionActionsResponse, SessionWire, TaskRunWire } from '../api/types'
import { createPendingOperationsStore } from './pendingOperations'
import {
  TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE,
  TASK_STATUS_LABELS,
  createLifecycleConfirmSnapshot,
  describeSessionAction,
  describeSessionActions,
  executeSessionLifecycle,
  formatTaskStatusLabel,
  isStaleConflictError,
  retryPendingArchive,
  updateSessionMetadataSafely,
} from './sessionLifecycle'
import { SafeStorage } from './storage'

function createMemoryBacking(): Storage {
  const map = new Map<string, string>()
  return {
    get length() {
      return map.size
    },
    clear: () => map.clear(),
    getItem: (k: string) => map.get(k) ?? null,
    key: (i: number) => [...map.keys()][i] ?? null,
    removeItem: (k: string) => {
      map.delete(k)
    },
    setItem: (k: string, v: string) => {
      map.set(k, String(v))
    },
  }
}

function makeSession(overrides: Partial<SessionWire> = {}): SessionWire {
  return {
    session_id: 'ses_1',
    lifecycle: 'active',
    health: 'ok',
    created_at: '2026-12-15T00:00:00Z',
    updated_at: '2026-12-15T00:01:00Z',
    current_task_run_id: null,
    parent_session_id: null,
    metadata: { title: 'Demo', pinned: false, revision: 1 },
    ...overrides,
  }
}

function makeTask(overrides: Partial<TaskRunWire & { cancellable?: boolean }> = {}): TaskRunWire & {
  cancellable?: boolean
} {
  return {
    task_run_id: 'task_1',
    session_id: 'ses_1',
    purpose: 'user',
    status: 'open',
    attempt: 1,
    row_version: 3,
    created_at: '2026-12-15T00:00:00Z',
    updated_at: '2026-12-15T00:01:00Z',
    accepted_at: null,
    closed_at: null,
    cancellable: true,
    ...overrides,
  }
}

function makeActionsResponse(
  overrides: Partial<SessionActionsResponse> = {},
): SessionActionsResponse {
  return {
    session: makeSession(),
    metadata: { title: 'Demo', pinned: false, revision: 1 },
    current_task: null,
    driving: false,
    queued_input_count: 0,
    is_user_session: true,
    active_workflow_runs: [],
    actions: {
      archive: { allowed: true, mode: 'allowed', reasons: [] },
      unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
      fork: { allowed: true, mode: 'allowed', reasons: [] },
    },
    ...overrides,
  }
}

describe('sessionLifecycle presentation and labels', () => {
  it('formats real task statuses and differentiates archive, unarchive, and fork reasons', () => {
    expect(TASK_STATUS_LABELS.queued).toBe('排队中')
    expect(TASK_STATUS_LABELS.running).toBe('运行中')
    expect(TASK_STATUS_LABELS.awaiting_approval).toBe('待审批')
    expect(TASK_STATUS_LABELS.awaiting_acceptance).toBe('待验收')
    expect(TASK_STATUS_LABELS.ready_for_acceptance).toBe('待验收')
    expect(TASK_STATUS_LABELS.completed).toBe('已完成')
    expect(TASK_STATUS_LABELS.cancelled).toBe('已取消')
    expect(TASK_STATUS_LABELS.failed).toBe('失败')
    expect(TASK_STATUS_LABELS.interrupted).toBe('已中断')
    expect(formatTaskStatusLabel('ready_for_acceptance')).toBe('待验收')
    expect(formatTaskStatusLabel(undefined)).toBe('状态待确认')

    // 1. Direct archive
    const direct = describeSessionActions(makeActionsResponse())
    expect(direct.archive.allowed).toBe(true)
    expect(direct.archive.mode).toBe('allowed')
    expect(direct.archive.summary).toContain('直接归档')
    expect(direct.unarchive.allowed).toBe(false)
    expect(direct.unarchive.reasons[0]).toContain('无需恢复')

    // 2. cancel_task_first shows real task status (ready_for_acceptance, not blind "运行中")
    const cancelFirst = describeSessionAction(
      'archive',
      makeActionsResponse({
        session: makeSession({ current_task_run_id: 'task_1' }),
        current_task: makeTask({ status: 'ready_for_acceptance', cancellable: true }),
        actions: {
          archive: { allowed: true, mode: 'cancel_task_first', reasons: ['cancellable_task'] },
          unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
          fork: { allowed: true, mode: 'allowed', reasons: [] },
        },
      }),
    )
    expect(cancelFirst.allowed).toBe(true)
    expect(cancelFirst.mode).toBe('cancel_task_first')
    expect(cancelFirst.taskStatusLabel).toBe('待验收')
    expect(cancelFirst.summary).toContain('待验收')
    expect(cancelFirst.summary).not.toContain('运行中')
    expect(cancelFirst.guidance).toBe('cancel_task')

    // 3. Blocked by driving / queued_inputs / workflow / execution_session
    const drivingBlock = describeSessionAction(
      'archive',
      makeActionsResponse({
        driving: true,
        actions: {
          archive: { allowed: false, mode: 'blocked', reasons: ['driving'] },
          unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
          fork: { allowed: false, mode: 'blocked', reasons: ['driving'] },
        },
      }),
    )
    expect(drivingBlock.guidance).toBe('view_run')
    expect(drivingBlock.summary).toContain('正在执行')

    const queueBlock = describeSessionAction(
      'archive',
      makeActionsResponse({
        queued_input_count: 3,
        actions: {
          archive: {
            allowed: false,
            mode: 'blocked',
            reasons: [{ code: 'queued_inputs', count: 3 }],
          },
          unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
          fork: { allowed: false, mode: 'blocked', reasons: ['queued_inputs'] },
        },
      }),
    )
    expect(queueBlock.guidance).toBe('handle_queue')
    expect(queueBlock.summary).toContain('3 条排队输入')

    const workflowBlock = describeSessionAction(
      'archive',
      makeActionsResponse({
        active_workflow_runs: [{ workflow_run_id: 'wrun_1' }],
        actions: {
          archive: { allowed: false, mode: 'blocked', reasons: ['active_workflow'] },
          unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
          fork: { allowed: false, mode: 'blocked', reasons: ['active_workflow'] },
        },
      }),
    )
    expect(workflowBlock.guidance).toBe('view_workflow')
    expect(workflowBlock.summary).toContain('工作流')

    const execSessionBlock = describeSessionAction(
      'archive',
      makeActionsResponse({
        is_user_session: false,
        actions: {
          archive: { allowed: false, mode: 'blocked', reasons: ['execution_session'] },
          unarchive: { allowed: false, mode: 'blocked', reasons: ['execution_session'] },
          fork: { allowed: false, mode: 'blocked', reasons: ['execution_session'] },
        },
      }),
    )
    expect(execSessionBlock.summary).toContain('工作流执行子会话')

    // 4. Archived + health warning (needs_recovery / quarantined / read_only)
    const archivedNeedsRecovery = describeSessionActions(
      makeActionsResponse({
        session: makeSession({ lifecycle: 'archived', health: 'needs_recovery' }),
        actions: {
          archive: { allowed: false, mode: 'blocked', reasons: ['already_archived'] },
          unarchive: {
            allowed: true,
            mode: 'allowed',
            reasons: [],
            health_warning: '恢复后仍需进入会话恢复流程处理待恢复状态',
          },
          fork: { allowed: false, mode: 'blocked', reasons: ['needs_recovery'] },
        },
      }),
    )
    expect(archivedNeedsRecovery.unarchive.allowed).toBe(true)
    expect(archivedNeedsRecovery.unarchive.healthWarning).toContain('恢复')
    expect(archivedNeedsRecovery.fork.allowed).toBe(false)
    expect(archivedNeedsRecovery.fork.guidance).toBe('recover_session')
    expect(archivedNeedsRecovery.fork.summary).toContain('待恢复')

    const quarantined = describeSessionAction(
      'archive',
      makeActionsResponse({
        session: makeSession({ health: 'quarantined' }),
        actions: {
          archive: { allowed: false, mode: 'blocked', reasons: ['quarantined'] },
          unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
          fork: { allowed: false, mode: 'blocked', reasons: ['quarantined'] },
        },
      }),
    )
    expect(quarantined.guidance).toBe('recover_session')
    expect(quarantined.summary).toContain('已隔离')

    const readOnly = describeSessionAction(
      'archive',
      makeActionsResponse({
        session: makeSession({ health: 'read_only' }),
        actions: {
          archive: { allowed: false, mode: 'blocked', reasons: ['read_only'] },
          unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
          fork: { allowed: false, mode: 'blocked', reasons: ['read_only'] },
        },
      }),
    )
    expect(readOnly.summary).toContain('只读')
  })
})

describe('sessionLifecycle execution and recovery', () => {
  it('executes direct archive and unarchive against explicit target workspace URLs', async () => {
    const requests: Array<{ url: string; method: string; body: unknown }> = []
    const fetchImpl: typeof fetch = async (input, init) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : null
      requests.push({ url, method, body })
      if (url.endsWith('/archive')) {
        return new Response(
          JSON.stringify({
            session: makeSession({ lifecycle: 'archived', updated_at: '2026-12-15T00:02:00Z' }),
            disposition: 'accepted',
          }),
        )
      }
      if (url.endsWith('/unarchive')) {
        return new Response(
          JSON.stringify({
            session: makeSession({ lifecycle: 'active', updated_at: '2026-12-15T00:03:00Z' }),
            disposition: 'accepted',
          }),
        )
      }
      return new Response('not found', { status: 404 })
    }

    const client = new ApiClient({
      baseUrl: '',
      token: 't',
      workspaceId: 'ws_ambient',
      fetchImpl,
    })
    const pendingStore = createPendingOperationsStore({
      storage: new SafeStorage('session', () => createMemoryBacking()),
    })

    const archiveSnap = createLifecycleConfirmSnapshot({
      workspaceId: 'ws_other',
      actions: makeActionsResponse(),
      archiveCommandId: 'cmd_arch_direct',
    })
    const res1 = await executeSessionLifecycle({
      client,
      snapshot: archiveSnap,
      action: 'archive',
      pending: { store: pendingStore, coreInstanceId: 'core_1' },
    })
    expect(res1.status).toBe('archived')
    expect(pendingStore.findPendingBusinessOps()).toHaveLength(0)

    const unarchiveSnap = createLifecycleConfirmSnapshot({
      workspaceId: 'ws_other',
      actions: makeActionsResponse({
        session: makeSession({ lifecycle: 'archived', updated_at: '2026-12-15T00:02:00Z' }),
      }),
      archiveCommandId: 'cmd_unarch_direct',
    })
    const res2 = await executeSessionLifecycle({
      client,
      snapshot: unarchiveSnap,
      action: 'unarchive',
      pending: { store: pendingStore, coreInstanceId: 'core_1' },
    })
    expect(res2.status).toBe('unarchived')

    expect(requests).toEqual([
      {
        url: '/v1/workspaces/ws_other/sessions/ses_1/archive',
        method: 'POST',
        body: { command_id: 'cmd_arch_direct', expected_updated_at: '2026-12-15T00:01:00Z' },
      },
      {
        url: '/v1/workspaces/ws_other/sessions/ses_1/unarchive',
        method: 'POST',
        body: { command_id: 'cmd_unarch_direct', expected_updated_at: '2026-12-15T00:02:00Z' },
      },
    ])
  })

  it('runs cross-workspace cancel-then-archive using target wid URLs and archive_guard / archive_precondition', async () => {
    const requests: Array<{ url: string; body: unknown }> = []
    const fetchImpl: typeof fetch = async (input, init) => {
      const url = String(input)
      const body = init?.body ? JSON.parse(String(init.body)) : null
      requests.push({ url, body })

      if (url === '/v1/workspaces/ws_other/tasks/task_1/cancel') {
        return new Response(
          JSON.stringify({
            result: {
              task: makeTask({ status: 'cancelled', row_version: 4 }),
              archive_precondition: {
                session_id: 'ses_1',
                updated_at: '2026-12-15T00:05:00Z',
                end_record_id: 'rec_9',
              },
            },
            receipt: { disposition: 'accepted' },
          }),
        )
      }
      if (url === '/v1/workspaces/ws_other/sessions/ses_1/archive') {
        return new Response(
          JSON.stringify({
            session: makeSession({ lifecycle: 'archived', updated_at: '2026-12-15T00:06:00Z' }),
            disposition: 'accepted',
          }),
        )
      }
      return new Response('not found', { status: 404 })
    }

    const client = new ApiClient({
      baseUrl: '',
      token: 't',
      workspaceId: 'ws_active',
      fetchImpl,
    })
    const pendingStore = createPendingOperationsStore({
      storage: new SafeStorage('session', () => createMemoryBacking()),
    })

    const snap = createLifecycleConfirmSnapshot({
      workspaceId: 'ws_other',
      actions: makeActionsResponse({
        session: makeSession({ current_task_run_id: 'task_1' }),
        current_task: makeTask({ row_version: 3, status: 'ready_for_acceptance' }),
      }),
      endRecordId: 'rec_9',
      cancelCommandId: 'cmd_cancel_1',
      archiveCommandId: 'cmd_archive_1',
    })

    const res = await executeSessionLifecycle({
      client,
      snapshot: snap,
      action: 'archive',
      pending: { store: pendingStore, coreInstanceId: 'core_1' },
    })

    expect(res.status).toBe('archived')
    expect(pendingStore.findPendingBusinessOps()).toHaveLength(0)
    expect(requests).toEqual([
      {
        url: '/v1/workspaces/ws_other/tasks/task_1/cancel',
        body: {
          command_id: 'cmd_cancel_1',
          expected_row_version: 3,
          archive_guard: {
            session_id: 'ses_1',
            expected_updated_at: '2026-12-15T00:01:00Z',
            expected_end_record_id: 'rec_9',
          },
        },
      },
      {
        url: '/v1/workspaces/ws_other/sessions/ses_1/archive',
        body: {
          command_id: 'cmd_archive_1',
          expected_updated_at: '2026-12-15T00:05:00Z',
        },
      },
    ])
  })

  it('refuses auto-archive when archive_precondition is missing or null and stops with needs_reconfirm', async () => {
    const cancelTaskInWorkspace = vi.fn().mockResolvedValue({
      task: makeTask({ status: 'cancelled', row_version: 4 }),
      archive_precondition: null,
      disposition: 'replay',
    })
    const sessionLifecycle = vi.fn()
    const sessionActions = vi.fn().mockResolvedValue(
      makeActionsResponse({
        session: makeSession({ updated_at: '2026-12-15T00:09:00Z', current_task_run_id: null }),
      }),
    )

    const client = {
      cancelTaskInWorkspace,
      sessionLifecycle,
      sessionActions,
      commandReceipt: vi.fn(),
    } as unknown as ApiClient
    const pendingStore = createPendingOperationsStore({
      storage: new SafeStorage('session', () => createMemoryBacking()),
    })

    const snap = createLifecycleConfirmSnapshot({
      workspaceId: 'ws_b',
      actions: makeActionsResponse({
        session: makeSession({ current_task_run_id: 'task_1' }),
        current_task: makeTask({ row_version: 3 }),
      }),
      cancelCommandId: 'cmd_cancel_replay',
      archiveCommandId: 'cmd_arch_never',
    })

    const res = await executeSessionLifecycle({
      client,
      snapshot: snap,
      action: 'archive',
      pending: { store: pendingStore, coreInstanceId: 'core_1' },
    })

    expect(res.status).toBe('needs_reconfirm')
    if (res.status === 'needs_reconfirm') {
      expect(res.reason).toBe('missing_archive_precondition')
      expect(res.latestActions?.session.updated_at).toBe('2026-12-15T00:09:00Z')
    }
    // NEVER guess updated_at and NEVER auto-archive!
    expect(sessionLifecycle).not.toHaveBeenCalled()
    expect(sessionActions).toHaveBeenCalledWith('ws_b', 'ses_1')
    expect(pendingStore.findPendingBusinessOps()[0]?.phase).toBe('needs_confirm')
  })

  it('probes commandReceipt + sessionActions when cancel throws network/500 error without blindly re-issuing cancel', async () => {
    const cancelTaskInWorkspace = vi
      .fn()
      .mockRejectedValue(new ApiError(0, 'network_error', 'connection dropped'))
    const commandReceipt = vi.fn().mockResolvedValue({
      found: true,
      receipt: {
        command_id: 'cmd_cancel_lost',
        operation: 'task_cancel',
        result_kind: 'task',
        result_id: 'task_1',
        session_id: 'ses_1',
        row_version: 4,
        created_at: '2026-12-15T00:02:00Z',
      },
    })
    const sessionActions = vi.fn().mockResolvedValue(
      makeActionsResponse({
        session: makeSession({ updated_at: '2026-12-15T00:02:00Z', current_task_run_id: null }),
      }),
    )
    const sessionLifecycle = vi.fn()

    const client = {
      cancelTaskInWorkspace,
      commandReceipt,
      sessionActions,
      sessionLifecycle,
    } as unknown as ApiClient

    const snap = createLifecycleConfirmSnapshot({
      workspaceId: 'ws_b',
      actions: makeActionsResponse({
        session: makeSession({ current_task_run_id: 'task_1' }),
        current_task: makeTask({ row_version: 3 }),
      }),
      cancelCommandId: 'cmd_cancel_lost',
      archiveCommandId: 'cmd_arch_lost',
    })

    const res = await executeSessionLifecycle({
      client,
      snapshot: snap,
      action: 'archive',
    })

    expect(cancelTaskInWorkspace).toHaveBeenCalledTimes(1)
    expect(commandReceipt).toHaveBeenCalledWith('ws_b', 'cmd_cancel_lost')
    expect(sessionActions).toHaveBeenCalledWith('ws_b', 'ses_1')
    expect(sessionLifecycle).not.toHaveBeenCalled()
    expect(res.status).toBe('needs_reconfirm')
    if (res.status === 'needs_reconfirm') {
      expect(res.reason).toBe('cancel_response_lost')
      expect(res.receiptLookup?.found).toBe(true)
    }
  })

  it('enters task_cancelled_archive_pending on archive failure and retries ONLY archive with original archiveCommandId', async () => {
    const pendingStore = createPendingOperationsStore({
      storage: new SafeStorage('session', () => createMemoryBacking()),
    })

    const cancelTaskInWorkspace = vi.fn().mockResolvedValue({
      task: makeTask({ status: 'cancelled', row_version: 4 }),
      archive_precondition: {
        session_id: 'ses_1',
        updated_at: '2026-12-15T00:03:00Z',
        end_record_id: 'rec_9',
      },
      disposition: 'accepted',
    })
    const sessionLifecycle = vi
      .fn()
      .mockRejectedValueOnce(new ApiError(503, 'busy', 'temporarily busy'))
      .mockResolvedValueOnce({
        session: makeSession({ lifecycle: 'archived', updated_at: '2026-12-15T00:04:00Z' }),
        disposition: 'accepted',
      })
    const sessionActions = vi.fn().mockResolvedValue(
      makeActionsResponse({
        session: { ...makeSession({ updated_at: '2026-12-15T00:03:00Z' }), last_record_id: 'rec_9' },
        current_task: null,
      }),
    )
    const commandReceipt = vi.fn().mockResolvedValue({ found: false, receipt: null })

    const client = {
      cancelTaskInWorkspace,
      sessionLifecycle,
      sessionActions,
      commandReceipt,
    } as unknown as ApiClient

    const snap = createLifecycleConfirmSnapshot({
      workspaceId: 'ws_b',
      actions: makeActionsResponse({
        session: makeSession({ current_task_run_id: 'task_1' }),
        current_task: makeTask({ row_version: 3 }),
      }),
      endRecordId: 'rec_9',
      cancelCommandId: 'cmd_cancel_ok',
      archiveCommandId: 'cmd_arch_retry',
    })

    const firstAttempt = await executeSessionLifecycle({
      client,
      snapshot: snap,
      action: 'archive',
      pending: { store: pendingStore, coreInstanceId: 'core_1' },
    })

    expect(firstAttempt.status).toBe('task_cancelled_archive_pending')
    if (firstAttempt.status !== 'task_cancelled_archive_pending') return
    expect(firstAttempt.message).toBe(TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE)
    expect(firstAttempt.pendingOp.phase).toBe('task_cancelled_archive_pending')
    expect(firstAttempt.pendingOp.archiveCommandId).toBe('cmd_arch_retry')
    expect(firstAttempt.pendingOp.archivePrecondition).toEqual({
      session_id: 'ses_1',
      updated_at: '2026-12-15T00:03:00Z',
      end_record_id: 'rec_9',
    })

    // Single-step retry: ONLY calls sessionLifecycle with original archiveCommandId & precondition.updated_at
    const retryResult = await retryPendingArchive(client, firstAttempt.pendingOp, pendingStore)
    expect(retryResult.status).toBe('archived')
    expect(cancelTaskInWorkspace).toHaveBeenCalledTimes(1)
    expect(sessionLifecycle).toHaveBeenCalledTimes(2)
    expect(sessionLifecycle).toHaveBeenLastCalledWith(
      'ws_b',
      'ses_1',
      'archive',
      '2026-12-15T00:03:00Z',
      'cmd_arch_retry',
    )
    expect(pendingStore.findPendingBusinessOps()).toHaveLength(0)
  })

  it('refuses retryPendingArchive and transitions to needs_reconfirm when new task starts, version drifts, or message is added', async () => {
    const baseOp = createPendingOperationsStore({
      storage: new SafeStorage('session', () => createMemoryBacking()),
    }).recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_b',
      parentSessionId: 'ses_1',
      opKind: 'archive',
      targetBoundaryKey: 'archive:2026-12-15T00:01:00Z:rec_9',
      commandId: 'cmd_cancel_1',
      cancelCommandId: 'cmd_cancel_1',
      cancelTaskId: 'task_1',
      archiveCommandId: 'cmd_arch_1',
      phase: 'task_cancelled_archive_pending',
      archivePrecondition: {
        session_id: 'ses_1',
        updated_at: '2026-12-15T00:03:00Z',
        end_record_id: 'rec_9',
      },
    })

    const scenarios: Array<{ label: string; actions: SessionActionsResponse; expectedReason: string }> = [
      {
        label: 'new task started',
        actions: makeActionsResponse({
          session: makeSession({
            updated_at: '2026-12-15T00:03:00Z',
            current_task_run_id: 'task_new_2',
          }),
          current_task: makeTask({ task_run_id: 'task_new_2', row_version: 1 }),
        }),
        expectedReason: 'new_or_active_task_present',
      },
      {
        label: 'updated_at drifted',
        actions: makeActionsResponse({
          session: makeSession({
            updated_at: '2026-12-15T00:09:99Z',
            current_task_run_id: null,
          }),
        }),
        expectedReason: 'session_version_drifted',
      },
      {
        label: 'history boundary missing after cancellation',
        actions: makeActionsResponse({
          session: makeSession({ updated_at: '2026-12-15T00:03:00Z' }),
        }),
        expectedReason: 'history_end_drifted',
      },
      {
        label: 'message added (end record drifted)',
        actions: makeActionsResponse({
          session: { ...makeSession({ updated_at: '2026-12-15T00:03:00Z' }), last_record_id: 'rec_10' },
        }),
        expectedReason: 'history_end_drifted',
      },
      {
        label: 'queued inputs arrived',
        actions: makeActionsResponse({
          session: makeSession({ updated_at: '2026-12-15T00:03:00Z' }),
          queued_input_count: 1,
        }),
        expectedReason: 'queued_inputs_present',
      },
      {
        label: 'session became unhealthy',
        actions: makeActionsResponse({
          session: makeSession({ updated_at: '2026-12-15T00:03:00Z', health: 'needs_recovery' }),
        }),
        expectedReason: 'session_unhealthy',
      },
    ]

    for (const scenario of scenarios) {
      const store = createPendingOperationsStore({
        storage: new SafeStorage('session', () => createMemoryBacking()),
      })
      const op = store.recordBusinessOp(baseOp)
      const sessionLifecycle = vi.fn()
      const client = {
        sessionActions: vi.fn().mockResolvedValue(scenario.actions),
        commandReceipt: vi.fn().mockResolvedValue({ found: false, receipt: null }),
        sessionLifecycle,
      } as unknown as ApiClient

      const res = await retryPendingArchive(client, op, store)
      expect(res.status, scenario.label).toBe('needs_reconfirm')
      if (res.status === 'needs_reconfirm') {
        expect(res.reason, scenario.label).toBe(scenario.expectedReason)
      }
      expect(sessionLifecycle, scenario.label).not.toHaveBeenCalled()
      expect(store.getBusinessOp(op)?.phase, scenario.label).toBe('needs_confirm')
    }
  })

  it('reconciles lost archive response via commandReceipt for both retryPendingArchive and direct archive', async () => {
    const store = createPendingOperationsStore({
      storage: new SafeStorage('session', () => createMemoryBacking()),
    })

    // 1. retryPendingArchive finds archive already completed via receipt + archived session
    const pendingOp = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_b',
      parentSessionId: 'ses_1',
      opKind: 'archive',
      targetBoundaryKey: 'archive:1',
      commandId: 'cmd_cancel_1',
      archiveCommandId: 'cmd_arch_done',
      phase: 'task_cancelled_archive_pending',
      archivePrecondition: {
        session_id: 'ses_1',
        updated_at: '2026-12-15T00:03:00Z',
        end_record_id: 'rec_9',
      },
    })

    const alreadyArchivedClient = {
      sessionActions: vi.fn().mockResolvedValue(
        makeActionsResponse({
          session: makeSession({ lifecycle: 'archived', updated_at: '2026-12-15T00:04:00Z' }),
        }),
      ),
      commandReceipt: vi.fn().mockResolvedValue({
        found: true,
        receipt: {
          command_id: 'cmd_arch_done',
          operation: 'session_archive',
          result_kind: 'session',
          result_id: 'ses_1',
          session_id: 'ses_1',
          row_version: null,
          created_at: '2026-12-15T00:04:00Z',
        },
      }),
      sessionLifecycle: vi.fn(),
    } as unknown as ApiClient

    const r1 = await retryPendingArchive(alreadyArchivedClient, pendingOp, store)
    expect(r1.status).toBe('archived')
    expect(alreadyArchivedClient.sessionLifecycle).not.toHaveBeenCalled()
    expect(store.getBusinessOp(pendingOp)).toBeUndefined()

    // 2. Direct archive throws network error -> probes receipt + sessionActions
    const snap = createLifecycleConfirmSnapshot({
      workspaceId: 'ws_b',
      actions: makeActionsResponse(),
      archiveCommandId: 'cmd_direct_lost',
    })
    const directLostConfirmedClient = {
      sessionLifecycle: vi
        .fn()
        .mockRejectedValue(new ApiError(0, 'network_error', 'connection reset')),
      commandReceipt: vi.fn().mockResolvedValue({
        found: true,
        receipt: {
          command_id: 'cmd_direct_lost',
          operation: 'session_archive',
          result_kind: 'session',
          result_id: 'ses_1',
          session_id: 'ses_1',
          row_version: null,
          created_at: '2026-12-15T00:05:00Z',
        },
      }),
      sessionActions: vi.fn().mockResolvedValue(
        makeActionsResponse({
          session: makeSession({ lifecycle: 'archived', updated_at: '2026-12-15T00:05:00Z' }),
        }),
      ),
      cancelTaskInWorkspace: vi.fn(),
    } as unknown as ApiClient

    const r2 = await executeSessionLifecycle({
      client: directLostConfirmedClient,
      snapshot: snap,
      action: 'archive',
      pending: { store, coreInstanceId: 'core_1' },
    })
    expect(r2.status).toBe('archived')
    expect(store.findPendingBusinessOps()).toHaveLength(0)

    // 3. Direct archive response lost & receipt NOT found -> response_lost retaining commandId
    const directLostUnconfirmedClient = {
      sessionLifecycle: vi
        .fn()
        .mockRejectedValue(new ApiError(502, 'unknown', 'bad gateway')),
      commandReceipt: vi.fn().mockResolvedValue({ found: false, receipt: null }),
      sessionActions: vi.fn().mockResolvedValue(makeActionsResponse()),
      cancelTaskInWorkspace: vi.fn(),
    } as unknown as ApiClient

    const r3 = await executeSessionLifecycle({
      client: directLostUnconfirmedClient,
      snapshot: snap,
      action: 'archive',
      pending: { store, coreInstanceId: 'core_1' },
    })
    expect(r3.status).toBe('response_lost')
    if (r3.status === 'response_lost') {
      expect(r3.commandId).toBe('cmd_direct_lost')
      expect(r3.pendingOp?.archiveCommandId).toBe('cmd_direct_lost')
    }
  })

  it('classifies 409 STALE conflicts cleanly and preserves unsubmitted title draft while refreshing sessionActions', async () => {
    const staleErr = new ApiError(409, 'stale', 'revision mismatch')
    const nonStaleErr = new ApiError(503, 'busy', 'busy')
    expect(isStaleConflictError(staleErr)).toBe(true)
    expect(isStaleConflictError(nonStaleErr)).toBe(false)

    const refreshed = makeActionsResponse({
      metadata: { title: 'Server Updated Title', pinned: true, revision: 5 },
    })
    const client = {
      sessionMetadata: vi.fn().mockRejectedValue(staleErr),
      sessionActions: vi.fn().mockResolvedValue(refreshed),
    } as unknown as ApiClient

    const res = await updateSessionMetadataSafely({
      client,
      workspaceId: 'ws_a',
      sessionId: 'ses_1',
      expectedRevision: 1,
      title: 'My Unsubmitted Draft Title',
    })

    expect(res.status).toBe('stale_conflict')
    if (res.status === 'stale_conflict') {
      expect(res.draftTitle).toBe('My Unsubmitted Draft Title')
      expect(res.latestActions?.metadata.revision).toBe(5)
    }
    expect(client.sessionActions).toHaveBeenCalledWith('ws_a', 'ses_1')
  })
})
