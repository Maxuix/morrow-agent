// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, type ApiClient } from '../api/client'
import type { CheckpointsPreviewResponse, SessionActionsResponse, SessionWire } from '../api/types'
import { PendingOperationsStore } from '../state/pendingOperations'
import { SafeStorage } from '../state/storage'
import { SessionActions } from './SessionActions'

const session: SessionWire = {
  session_id: 'ses_demo_123456789',
  lifecycle: 'active',
  health: 'ok',
  created_at: '2026-12-10T08:00:00Z',
  updated_at: '2026-12-10T09:15:30Z',
  current_task_run_id: 'task_running_1',
  parent_session_id: null,
  metadata: { title: '重构认证模块', pinned: false, revision: 2 },
}

describe('SessionActions (S2-B3-4)', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('renders server boundary previews, degrades missing summary/time, disables invalid checkpoints, and submits expected_end_record_id', async () => {
    const user = userEvent.setup()
    const onFork = vi.fn()
    const onChanged = vi.fn(async () => {})
    const sessionFork = vi.fn(async () => ({ session: { ...session, session_id: 'ses_fork_1' } }))
    const cancelTask = vi.fn(async () => ({}))
    const sessionLifecycle = vi.fn(async () => ({ session }))
    const chatSnapshot = vi.fn()
    const clipboard = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()

    const preview: CheckpointsPreviewResponse = {
      forkable: true,
      blocked_reason: null,
      current_end: {
        record_id: 'rec_end_2',
        conversation_position: 6,
        turn_number: 2,
        summary: '已完成第二轮登录修复',
        summary_role: 'assistant',
        boundary_at: '2026-12-10T09:10:00Z',
      },
      checkpoints: [
        {
          checkpoint_id: 'chk_turn1',
          source_end_position: 4,
          source_end_record_id: 'rec_end_1',
          turn_number: 1,
          summary: '第一轮登录检查',
          summary_role: 'assistant',
          boundary_at: '2026-12-10T08:30:00Z',
          valid: true,
        },
        {
          checkpoint_id: 'chk_no_meta',
          source_end_position: 2,
          source_end_record_id: 'rec_end_0',
          turn_number: 1,
          summary: null,
          boundary_at: null,
          valid: true,
        },
        {
          checkpoint_id: 'chk_bad',
          source_end_position: 3,
          source_end_record_id: 'rec_bad',
          turn_number: 1,
          summary: '损坏切点',
          boundary_at: null,
          valid: false,
          invalid_reason: 'record_mismatch',
        },
      ],
    }

    const client = {
      sessionCheckpoints: vi.fn(async () => preview),
      sessionActions: async () =>
          makeActions({
            session: { ...session, current_task_run_id: 'task_running_1' },
            current_task: {
              task_run_id: 'task_running_1',
              session_id: session.session_id,
              purpose: 'user',
              status: 'open',
              attempt: 1,
              row_version: 3,
              created_at: session.created_at,
              updated_at: session.updated_at,
              accepted_at: null,
              closed_at: null,
              cancellable: true,
            },
            actions: {
              archive: { allowed: true, mode: 'cancel_task_first', reasons: ['cancellable_task'], health_warning: null },
              unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'], health_warning: null },
              fork: { allowed: true, mode: 'direct', reasons: [], health_warning: null },
            },
          }),
      chatSnapshot,
      sessionFork,
      cancelTask,
      sessionLifecycle,
    } as unknown as ApiClient

    render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        onChanged={onChanged}
        onFork={onFork}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    await waitFor(() => expect(screen.getByRole('option', { name: /第 2 轮之后 · 已完成第二轮登录修复/ })).toBeDefined())
    expect(chatSnapshot).not.toHaveBeenCalled()

    const select = screen.getByLabelText<HTMLSelectElement>('分叉切点')
    const noMetaOption = screen.getByRole<HTMLOptionElement>('option', { name: '第 1 轮之后' })
    expect(noMetaOption.disabled).toBe(false)
    expect(noMetaOption.textContent).toBe('第 1 轮之后')

    const badOption = screen.getByRole<HTMLOptionElement>('option', { name: /边界不可验证，无法分叉.*record_mismatch/ })
    expect(badOption.disabled).toBe(true)

    // Technical ID and raw enums live behind collapsible details with copy button.
    expect(screen.queryByText('ses_demo_123456789')).toBeNull()
    await user.click(screen.getByText('技术标识与状态详情'))
    await user.click(screen.getByRole('button', { name: '复制会话 ID' }))
    expect(clipboard).toHaveBeenCalledWith('ses_demo_123456789')

    // Fork confirmation for current end shows summary, heritage notice, and submits expected_end_record_id.
    await user.click(screen.getByRole('button', { name: '从这条消息开始新对话' }))
    const forkConfirm = screen.getByRole('region', { name: '确认创建分叉对话' })
    expect(forkConfirm.textContent).toContain('重构认证模块')
    expect(forkConfirm.textContent).toContain('已完成第二轮登录修复')
    expect(forkConfirm.textContent).toContain('只继承对话历史，继续使用当前项目文件')
    expect(forkConfirm.textContent).toContain('不会停止原对话任务')
    await user.click(screen.getByRole('button', { name: '取消' }))
    expect(sessionFork).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: '从这条消息开始新对话' }))
    await user.click(screen.getByRole('button', { name: '确认开始新对话' }))
    expect(sessionFork).toHaveBeenCalledWith('ws_1', 'ses_demo_123456789', expect.any(String), {
      expected_end_record_id: 'rec_end_2',
    })
    expect(onFork).toHaveBeenCalledWith(expect.objectContaining({ session_id: 'ses_fork_1' }))

    // Selecting a valid checkpoint submits checkpoint_id.
    await user.selectOptions(select, 'chk_turn1')
    await user.click(screen.getByRole('button', { name: '从这条消息开始新对话' }))
    await user.click(screen.getByRole('button', { name: '确认开始新对话' }))
    expect(sessionFork).toHaveBeenLastCalledWith('ws_1', 'ses_demo_123456789', expect.any(String), {
      checkpoint_id: 'chk_turn1',
    })

    // Archive section stays independent and cancels cleanly.
    await user.click(screen.getByRole('button', { name: '结束当前任务并归档' }))
    const archiveConfirm = screen.getByRole('region', { name: '确认归档对话' })
    expect(archiveConfirm.textContent).toContain('先取消再归档')
    await user.click(screen.getByRole('button', { name: '取消' }))
    expect(cancelTask).not.toHaveBeenCalled()
    expect(sessionLifecycle).not.toHaveBeenCalled()
  })

  it('refreshes preview and asks for re-confirmation on 409 STALE', async () => {
    const user = userEvent.setup()
    const onFork = vi.fn()
    const sessionCheckpoints = vi
      .fn<() => Promise<CheckpointsPreviewResponse>>()
      .mockResolvedValueOnce({
        forkable: true,
        current_end: {
          record_id: 'rec_end_1',
          conversation_position: 2,
          turn_number: 1,
          summary: '第一轮回答',
          boundary_at: '2026-12-10T08:00:00Z',
        },
        checkpoints: [],
      })
      .mockResolvedValueOnce({
        forkable: true,
        current_end: {
          record_id: 'rec_end_2',
          conversation_position: 4,
          turn_number: 2,
          summary: '并发新增的第二轮',
          boundary_at: '2026-12-10T09:00:00Z',
        },
        checkpoints: [],
      })

    const sessionFork = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(409, 'stale', 'history changed', null, [], false, null, { reason: 'history_changed' }),
      )
      .mockResolvedValueOnce({ session: { ...session, session_id: 'ses_fork_fresh' } })

    const client = {
      sessionCheckpoints,
      sessionFork,
    } as unknown as ApiClient

    render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        onChanged={async () => {}}
        onFork={onFork}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    await waitFor(() => expect(screen.getByRole('option', { name: /第 1 轮之后 · 第一轮回答/ })).toBeDefined())

    await user.click(screen.getByRole('button', { name: '从这条消息开始新对话' }))
    await user.click(screen.getByRole('button', { name: '确认开始新对话' }))

    await waitFor(() => expect(sessionCheckpoints).toHaveBeenCalledTimes(2))
    expect(screen.getByRole('alert').textContent).toContain('重新确认')
    expect(screen.queryByRole('region', { name: '确认创建分叉对话' })).toBeNull()
    expect(screen.getByRole('option', { name: /第 2 轮之后 · 并发新增的第二轮/ })).toBeDefined()

    await user.click(screen.getByRole('button', { name: '从这条消息开始新对话' }))
    await user.click(screen.getByRole('button', { name: '确认开始新对话' }))
    expect(sessionFork).toHaveBeenLastCalledWith('ws_1', 'ses_demo_123456789', expect.any(String), {
      expected_end_record_id: 'rec_end_2',
    })
  })

  it('offers an ordinary new chat button instead of fake current-end fork when conversation is empty', async () => {
    const user = userEvent.setup()
    const onNew = vi.fn(async () => {})
    const client = {
      sessionCheckpoints: vi.fn(async () => ({
        forkable: false,
        blocked_reason: '当前对话暂无已完成轮次，暂不可分叉。',
        current_end: null,
        checkpoints: [],
      })),
    } as unknown as ApiClient

    render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        onChanged={async () => {}}
        onFork={() => {}}
        onNew={onNew}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    await waitFor(() => expect(screen.getByText('当前对话暂无已完成轮次，暂不可分叉。')).toBeDefined())
    expect(screen.queryByLabelText('分叉切点')).toBeNull()
    await user.click(screen.getByRole('button', { name: '新建空白对话' }))
    expect(onNew).toHaveBeenCalledTimes(1)
  })

  it('disables unverified legacy checkpoints without valid or turn_number fields', async () => {
    const user = userEvent.setup()
    const client = {
      sessionCheckpoints: vi.fn(async () => ({
        checkpoints: [{ checkpoint_id: 'chk_legacy', source_end_position: 4 }],
      })),
    } as unknown as ApiClient

    render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        onChanged={async () => {}}
        onFork={() => {}}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    const legacyOption = await screen.findByRole<HTMLOptionElement>('option', { name: '边界不可验证，无法分叉' })
    expect(legacyOption.disabled).toBe(true)
  })
})

function memStore() {
  const m = new Map<string, string>()
  return new PendingOperationsStore({
    storage: new SafeStorage('session', () => ({
      get length() { return m.size },
      clear: () => m.clear(),
      key: i => [...m.keys()][i] ?? null,
      getItem: k => m.get(k) ?? null,
      setItem: (k, v) => { m.set(k, v) },
      removeItem: k => { m.delete(k) },
    })),
  })
}

function makeActions(overrides: Partial<SessionActionsResponse> = {}): SessionActionsResponse {
  return {
    session: { ...session, current_task_run_id: null },
    metadata: session.metadata!,
    current_task: null,
    driving: false,
    queued_input_count: 0,
    is_user_session: true,
    active_workflow_runs: [],
    actions: {
      archive: { allowed: true, mode: 'direct', reasons: [], health_warning: null },
      unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'], health_warning: null },
      fork: { allowed: true, mode: 'direct', reasons: [], health_warning: null },
    },
    ...overrides,
  }
}

describe('SessionActions (S2-B4-4 & S2-B4-5)', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('refreshes archive and restore actions without reopening the menu', async () => {
    const user = userEvent.setup()
    const active = makeActions()
    const archived = makeActions({
      session: { ...active.session, lifecycle: 'archived' },
      actions: { ...active.actions, unarchive: active.actions.archive },
    })
    let current = active
    const client = {
      sessionCheckpoints: async () => ({ checkpoints: [] }),
      sessionActions: async () => current,
      sessionLifecycle: async (_ws: string, _id: string, action: string) => {
        current = action === 'archive' ? archived : active
        return { session: current.session, disposition: 'accepted' }
      },
    } as unknown as ApiClient
    render(<SessionActions client={client} workspace="ws_1" session={active.session}
      active={false} pendingOperations={memStore()} activeCoreInstanceId="core_1"
      onChanged={async () => {}} onFork={() => {}} />)
    await user.click(screen.getByText('管理对话'))
    await user.click(await screen.findByRole('button', { name: '归档对话' }))
    await user.click(screen.getByRole('button', { name: '确认归档对话' }))
    await user.click(await screen.findByRole('button', { name: '恢复对话' }))
    expect(await screen.findByRole('button', { name: '归档对话' })).toBeDefined()
    expect(current).toBe(active)
  })

  it('displays real task status (待验收) from sessionActions and blocked reasons with guidance', async () => {
    const user = userEvent.setup()
    const onOpenWorkflow = vi.fn()
    const client = {
      sessionCheckpoints: vi.fn(async () => ({ forkable: true, blocked_reason: null, current_end: null, checkpoints: [] })),
      sessionActions: vi
        .fn()
        .mockResolvedValueOnce(
          makeActions({
            session: { ...session, current_task_run_id: 'task_acc_1' },
            current_task: {
              task_run_id: 'task_acc_1',
              session_id: session.session_id,
              purpose: 'user',
              status: 'ready_for_acceptance',
              attempt: 1,
              row_version: 3,
              created_at: session.created_at,
              updated_at: session.updated_at,
              accepted_at: null,
              closed_at: null,
              cancellable: true,
            },
            actions: {
              archive: { allowed: true, mode: 'cancel_task_first', reasons: ['cancellable_task'], health_warning: null },
              unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'], health_warning: null },
              fork: { allowed: true, mode: 'direct', reasons: [], health_warning: null },
            },
          }),
        )
        .mockResolvedValueOnce(
          makeActions({
            active_workflow_runs: ['wrun_1'],
            actions: {
              archive: { allowed: false, mode: 'blocked', reasons: ['active_workflow'], health_warning: null },
              unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'], health_warning: null },
              fork: { allowed: false, mode: 'blocked', reasons: ['active_workflow'], health_warning: null },
            },
          }),
        ),
    } as unknown as ApiClient

    const { rerender } = render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={{ ...session, current_task_run_id: 'task_acc_1' }}
        active={false}
        pendingOperations={memStore()}
        activeCoreInstanceId="core_1"
        onChanged={async () => {}}
        onFork={() => {}}
        onOpenWorkflow={onOpenWorkflow}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    await waitFor(() => expect(screen.getByText('当前任务状态：待验收')).toBeDefined())
    await user.click(screen.getByRole('button', { name: '结束当前任务并归档' }))
    const confirm = screen.getByRole('region', { name: '确认归档对话' })
    expect(confirm.textContent).toContain('待验收')
    expect(confirm.textContent).not.toContain('运行中')

    // Re-open with active_workflow block and verify guidance triggers workflow view.
    await user.click(screen.getByText('管理对话'))
    rerender(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={{ ...session, current_task_run_id: null }}
        active={false}
        pendingOperations={memStore()}
        activeCoreInstanceId="core_1"
        onChanged={async () => {}}
        onFork={() => {}}
        onOpenWorkflow={onOpenWorkflow}
      />,
    )
    await user.click(screen.getByText('管理对话'))
    await waitFor(() => expect(screen.getByRole('button', { name: '查看工作流' })).toBeDefined())
    await user.click(screen.getByRole('button', { name: '查看工作流' }))
    expect(onOpenWorkflow).toHaveBeenCalledTimes(1)
  })

  it('recovers task_cancelled_archive_pending via single-step retry without re-cancelling, and detects newer task drift', async () => {
    const user = userEvent.setup()
    const pendingOps = memStore()
    const precondition = { session_id: session.session_id, updated_at: '2026-12-10T09:16:00Z', end_record_id: 'rec_end_2' }
    let cancelled = false
    const cancelTaskInWorkspace = vi.fn(async () => {
      cancelled = true
      return {
        task: { task_run_id: 'task_running_1', row_version: 5 },
        archive_precondition: precondition,
      }
    })
    let archiveAttempts = 0
    const sessionLifecycle = vi.fn(async () => {
      archiveAttempts += 1
      if (archiveAttempts === 1) throw new ApiError(500, 'down', 'down')
      return { session: { ...session, lifecycle: 'archived', current_task_run_id: null }, disposition: 'applied' }
    })
    let allowCleanRetry = true
    const sessionActions = vi.fn(async () => {
      if (!cancelled) {
        return makeActions({
          session: { ...session, current_task_run_id: 'task_running_1' },
          current_task: {
            task_run_id: 'task_running_1',
            session_id: session.session_id,
            purpose: 'user',
            status: 'open',
            attempt: 1,
            row_version: 4,
            created_at: session.created_at,
            updated_at: session.updated_at,
            accepted_at: null,
            closed_at: null,
            cancellable: true,
          },
          actions: {
            archive: { allowed: true, mode: 'cancel_task_first', reasons: ['cancellable_task'], health_warning: null },
            unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'], health_warning: null },
            fork: { allowed: true, mode: 'direct', reasons: [], health_warning: null },
          },
        })
      }
      if (allowCleanRetry) {
        return makeActions({
          session: { ...session, updated_at: precondition.updated_at, current_task_run_id: null, last_record_id: 'rec_end_2' } as SessionWire,
        })
      }
      return makeActions({
        session: { ...session, updated_at: '2026-12-10T09:20:00Z', current_task_run_id: 'task_newer_2' },
        current_task: {
          task_run_id: 'task_newer_2',
          session_id: session.session_id,
          purpose: 'user',
          status: 'open',
          attempt: 1,
          row_version: 1,
          created_at: session.created_at,
          updated_at: '2026-12-10T09:20:00Z',
          accepted_at: null,
          closed_at: null,
          cancellable: true,
        },
      })
    })
    const commandReceipt = vi.fn(async () => ({ found: false, receipt: null }))
    const client = {
      sessionCheckpoints: vi.fn(async () => ({ forkable: true, blocked_reason: null, current_end: { record_id: 'rec_end_2' }, checkpoints: [] })),
      sessionActions,
      cancelTaskInWorkspace,
      sessionLifecycle,
      commandReceipt,
    } as unknown as ApiClient
    const onChanged = vi.fn(async () => {})

    render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        pendingOperations={pendingOps}
        activeCoreInstanceId="core_1"
        onChanged={onChanged}
        onFork={() => {}}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    await user.click(await screen.findByRole('button', { name: '结束当前任务并归档' }))
    await user.click(screen.getByRole('button', { name: '确认停止任务并归档' }))

    await waitFor(() => expect(screen.getByText('任务已取消，对话尚未归档')).toBeDefined())
    expect(cancelTaskInWorkspace).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: '重试归档' })).toBeDefined()

    // First verify invariant drift: if a newer task exists, retryPendingArchive refuses to cancel it and shows 重新核对状态.
    allowCleanRetry = false
    await user.click(screen.getByRole('button', { name: '重试归档' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '重新核对状态' })).toBeDefined())
    expect(cancelTaskInWorkspace).toHaveBeenCalledTimes(1)
    expect(sessionLifecycle).toHaveBeenCalledTimes(1)

    // Restore clean precondition op in store and succeed on single-step retry.
    pendingOps.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_1',
      parentSessionId: session.session_id,
      opKind: 'archive',
      targetBoundaryKey: `archive:${session.updated_at}:rec_end_2`,
      commandId: 'cmd_cancel_1',
      phase: 'task_cancelled_archive_pending',
      cancelCommandId: 'cmd_cancel_1',
      archiveCommandId: 'cmd_archive_1',
      archivePrecondition: precondition,
    })
    allowCleanRetry = true
    await user.click(await screen.findByRole('button', { name: '重试归档' }))
    await waitFor(() => expect(sessionLifecycle).toHaveBeenCalledTimes(2))
    expect(cancelTaskInWorkspace).toHaveBeenCalledTimes(1)
    expect(sessionLifecycle).toHaveBeenLastCalledWith('ws_1', session.session_id, 'archive', precondition.updated_at, 'cmd_archive_1')
  })

  it('reconciles lost fork responses across receipt hit, same-instance commandId reuse, and cross-instance safety', async () => {
    const user = userEvent.setup()
    const pendingOps = memStore()
    const onFork = vi.fn()
    const childSession: SessionWire = { ...session, session_id: 'ses_forked_hit', parent_session_id: session.session_id }
    const forkCalls: string[] = []
    let forkBehavior: 'fail_500' | 'succeed' = 'fail_500'
    let receiptFound = false
    const workspaces = vi.fn(async () => ({ items: [{ workspace_id: 'ws_1', available: true, removed: false }] }))
    const chatSession = vi.fn(async (_ws: string, sid: string) => ({ session: sid === childSession.session_id ? childSession : session }))
    const client = {
      sessionCheckpoints: vi.fn(async () => ({
        forkable: true,
        blocked_reason: null,
        current_end: { record_id: 'rec_end_2', turn_number: 2, summary: '第二轮', boundary_at: '2026-12-10T09:14:00Z' },
        checkpoints: [],
      })),
      sessionActions: vi.fn(async () => makeActions()),
      sessionFork: vi.fn(async (_ws: string, _sid: string, cmdId: string) => {
        forkCalls.push(cmdId)
        if (forkBehavior === 'fail_500') throw new ApiError(500, 'unavailable', 'lost')
        return { session: childSession }
      }),
      commandReceipt: vi.fn(async (_ws: string, cmdId: string) =>
        receiptFound
          ? {
              found: true,
              receipt: {
                command_id: cmdId,
                operation: 'chat_fork',
                result_kind: 'session',
                result_id: childSession.session_id,
                session_id: session.session_id,
                created_at: '2026-12-10T09:16:00Z',
              },
            }
          : { found: false, receipt: null },
      ),
      workspaces,
      chatSession,
    } as unknown as ApiClient

    const { rerender } = render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        pendingOperations={pendingOps}
        activeCoreInstanceId="core_1"
        onChanged={async () => {}}
        onFork={onFork}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    await user.click(await screen.findByRole('button', { name: '从这条消息开始新对话' }))
    await user.click(screen.getByRole('button', { name: '确认开始新对话' }))

    // Unconfirmed on same instance -> offers 尚未确认，继续核对 + 使用原命令重试.
    await waitFor(() => expect(screen.getByRole('button', { name: '尚未确认，继续核对' })).toBeDefined())
    expect(forkCalls).toHaveLength(1)
    const firstCmdId = forkCalls[0]!

    // Re-check hits receipt -> offers 已创建，打开新对话.
    receiptFound = true
    await user.click(screen.getByRole('button', { name: '尚未确认，继续核对' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '已创建，打开新对话' })).toBeDefined())
    await user.click(screen.getByRole('button', { name: '已创建，打开新对话' }))
    expect(onFork).toHaveBeenCalledWith(childSession)

    // Test same-instance retry reuses exact commandId, while instance change forbids silent retry.
    receiptFound = false
    forkBehavior = 'fail_500'
    await user.click(screen.getByRole('button', { name: '从这条消息开始新对话' }))
    await user.click(screen.getByRole('button', { name: '确认开始新对话' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '使用原命令重试' })).toBeDefined())
    const secondCmdId = forkCalls[1]!
    expect(secondCmdId).not.toBe(firstCmdId)

    forkBehavior = 'succeed'
    await user.click(screen.getByRole('button', { name: '使用原命令重试' }))
    await waitFor(() => expect(forkCalls[2]).toBe(secondCmdId))

    // Cross-instance unconfirmed pending op forbids silent retry and verifies parent availability.
    pendingOps.recordBusinessOp({
      coreInstanceId: 'core_old',
      workspaceId: 'ws_1',
      parentSessionId: session.session_id,
      opKind: 'fork',
      targetBoundaryKey: 'end:rec_end_2',
      commandId: 'cmd_cross_inst',
      phase: 'submitted',
    })
    await user.click(screen.getByText('管理对话'))
    rerender(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        pendingOperations={pendingOps}
        activeCoreInstanceId="core_new"
        onChanged={async () => {}}
        onFork={onFork}
      />,
    )
    await user.click(screen.getByText('管理对话'))
    await waitFor(() => expect(screen.getByText(/Core 已变更，禁止重发/)).toBeDefined())
    expect(screen.queryByRole('button', { name: '使用原命令重试' })).toBeNull()
    expect(workspaces).toHaveBeenCalled()
    expect(chatSession).toHaveBeenCalledWith('ws_1', session.session_id)
  })

  it('preserves unsaved title draft on 409 STALE metadata mutation', async () => {
    const user = userEvent.setup()
    const client = {
      sessionCheckpoints: vi.fn(async () => ({ forkable: false, blocked_reason: null, current_end: null, checkpoints: [] })),
      sessionActions: vi.fn(async () => makeActions()),
      sessionMetadata: vi.fn(async () => {
        throw new ApiError(409, 'stale', 'conflict')
      }),
    } as unknown as ApiClient

    render(
      <SessionActions
        client={client}
        workspace="ws_1"
        session={session}
        active={false}
        pendingOperations={memStore()}
        activeCoreInstanceId="core_1"
        onChanged={async () => {}}
        onFork={() => {}}
      />,
    )

    await user.click(screen.getByText('管理对话'))
    const input = screen.getByLabelText<HTMLInputElement>('对话名称')
    fireEvent.change(input, { target: { value: '未保存的新名称' } })
    await user.click(screen.getByRole('button', { name: '保存对话名称' }))

    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('已保留输入'))
    expect(screen.getByLabelText<HTMLInputElement>('对话名称').value).toBe('未保存的新名称')
  })
})
