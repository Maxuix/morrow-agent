// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import type { ApiClient, WorkspaceEntry, WorkspaceList } from '../api/client'
import { PendingOperationsStore } from '../state/pendingOperations'
import { SafeStorage } from '../state/storage'
import { WorkspaceManager, WorkspaceManagerDialog } from './WorkspaceManager'

function entry(id: string, name: string): WorkspaceEntry {
  return { workspace_id: id, path: `/tmp/${id}`, display_name: name, available: true, last_used_at: null, git_root: null }
}

const LIST: WorkspaceList = { items: [entry('ws_a', 'A'), entry('ws_b', 'B')], revision: 1 }

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

const flush = async () => { await act(async () => { await Promise.resolve() }) }

describe('WorkspaceManager workspace switch race', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    // jsdom lacks the dialog API used by WorkspaceManagerDialog.
    if (typeof HTMLDialogElement.prototype.showModal !== 'function') {
      HTMLDialogElement.prototype.showModal = function showModal() {
        this.setAttribute('open', '')
      }
      HTMLDialogElement.prototype.close = function close() {
        this.removeAttribute('open')
      }
    }
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
  })

  it('lets the newest click win when two choose chains overlap', async () => {
    const manages: Record<string, Deferred<unknown>> = { ws_a: deferred(), ws_b: deferred() }
    const client = {
      workspaces: async () => LIST,
      manageWorkspace: (id: string) => manages[id].promise,
    } as unknown as ApiClient
    const onSelect = vi.fn()
    act(() => {
      root.render(<WorkspaceManager client={client} selected={null} onSelect={onSelect} />)
    })
    const select = await screen.findByLabelText('选择工作区') as HTMLSelectElement
    // Two rapid changes before either manage call settles.
    act(() => { fireEvent.change(select, { target: { value: 'ws_a' } }) })
    act(() => { fireEvent.change(select, { target: { value: 'ws_b' } }) })
    expect(select.disabled).toBe(true)
    // B settles first, A last; the stale A chain must not commit its choice.
    await act(async () => { manages.ws_b.resolve({ workspace: entry('ws_b', 'B') }) })
    await flush()
    expect(onSelect).toHaveBeenCalledTimes(1)
    expect(onSelect).toHaveBeenLastCalledWith('ws_b')
    await act(async () => { manages.ws_a.resolve({ workspace: entry('ws_a', 'A') }) })
    await flush()
    expect(onSelect).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(select.disabled).toBe(false))
  })

  it('01.1: focuses path input when empty, explains empty browse roots, previews target path, and never registers on cancel', async () => {
    const user = userEvent.setup()
    const registerWorkspace = vi.fn()
    const onSelect = vi.fn()
    const onClose = vi.fn()
    const client = {
      workspaces: async () => ({ items: [], revision: 0 }),
      directories: async () => ({ roots: [], items: [] }),
      registerWorkspace,
    } as unknown as ApiClient

    act(() => {
      root.render(
        <WorkspaceManagerDialog
          client={client}
          selected={null}
          onSelect={onSelect}
          open
          onClose={onClose}
        />,
      )
    })

    const pathInput = await screen.findByLabelText<HTMLInputElement>('目录路径')
    await waitFor(() => expect(document.activeElement).toBe(pathInput))
    expect(screen.queryByText(/请先选择目录/)).toBeNull()
    expect(screen.queryByText(/持久登记/)).toBeNull()
    expect(screen.queryByText('选择目录')).toBeNull()

    await user.click(screen.getByRole('button', { name: '浏览可访问位置' }))
    await screen.findByText(/当前没有可浏览的目录入口/)

    await user.type(pathInput, '/repo/new-project')
    const confirmRegion = screen.getByLabelText('确认打开路径与登记说明')
    expect(confirmRegion.textContent).toContain('待登记路径')
    expect(confirmRegion.textContent).toContain('/repo/new-project')
    expect(confirmRegion.textContent).toContain('打开后会加入最近项目。')

    await user.click(screen.getByRole('radio', { name: '新建项目文件夹' }))
    expect(confirmRegion.textContent).toContain('将在本地创建新目录')
    await user.type(screen.getByLabelText('新文件夹名称'), 'sub')
    expect(confirmRegion.textContent).toContain('/repo/new-project/sub')
    expect(confirmRegion.textContent).toContain('将在本地创建该目录，打开后会加入最近项目。')

    await user.click(screen.getByRole('button', { name: '取消' }))
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(registerWorkspace).not.toHaveBeenCalled()
  })

  it('previews widened root, stale similar relink candidate, blocked relink, and create_resolution_changed fallback', async () => {
    const user = userEvent.setup()
    const onSelect = vi.fn(async () => true)
    const resolveWorkspace = vi.fn(async (req: { action: string; path: string; name?: string }) => {
      if (req.action === 'open' && req.path === '/repo/parent/sub') {
        return {
          action: 'open' as const,
          revision: 3,
          input_path: '/repo/parent/sub',
          canonical_path: '/repo/parent/sub',
          resolved_root: '/repo/parent',
          directory_token: 'dirv1_abc',
          git_root: '/repo/parent',
          predicted: false,
          outcome: 'create_new' as const,
          scope_widened: true,
          requires_confirmation: true,
          confirmation_reasons: ['scope_widened', 'stale_similar_workspaces'],
          matched_workspace: null,
          target_workspace: null,
          owner_workspace: null,
          stale_similar_workspaces: [
            { workspace_id: 'ws_stale', display_name: 'parent', path: '/old/parent' },
          ],
        }
      }
      if (req.action === 'relink') {
        return {
          action: 'relink' as const,
          revision: 3,
          input_path: req.path,
          canonical_path: req.path,
          resolved_root: req.path,
          directory_token: null,
          git_root: null,
          predicted: false,
          outcome: 'blocked_owned_by_other' as const,
          scope_widened: false,
          requires_confirmation: false,
          confirmation_reasons: [],
          matched_workspace: null,
          target_workspace: {
            workspace_id: 'ws_stale',
            display_name: 'parent',
            path: '/old/parent',
            old_path: '/old/parent',
          },
          owner_workspace: {
            workspace_id: 'ws_other',
            display_name: 'Other',
            path: '/repo/other',
          },
          stale_similar_workspaces: [],
        }
      }
      return {
        action: 'create' as const,
        revision: 3,
        input_path: '/repo/new-dir',
        canonical_path: '/repo/new-dir',
        resolved_root: '/repo/new-dir',
        directory_token: 'dirv1_create',
        git_root: null,
        predicted: true,
        outcome: 'create_new' as const,
        scope_widened: false,
        requires_confirmation: false,
        confirmation_reasons: [],
        matched_workspace: null,
        target_workspace: null,
        owner_workspace: null,
        stale_similar_workspaces: [],
      }
    })
    const { ApiError } = await import('../api/client')
    const registerWorkspace = vi.fn(async () => {
      throw new ApiError(409, 'stale', 'drifted', null, [], false, null, {
        reason: 'create_resolution_changed',
      })
    })
    const workspaceCommandReceipt = vi.fn(async () => ({
      found: false,
      matched: false,
      receipt: null,
    }))
    const directories = vi.fn(async (p?: string) => ({ path: p, items: [] }))

    const client = {
      workspaces: async () => ({
        items: [{ ...entry('ws_stale', 'parent'), available: false, path: '/old/parent' }],
        revision: 3,
        receipt_owner_id: 'ws_default',
      }),
      resolveWorkspace,
      registerWorkspace,
      workspaceCommandReceipt,
      directories,
    } as unknown as ApiClient

    act(() => {
      root.render(
        <WorkspaceManagerDialog
          client={client}
          selected="ws_default"
          onSelect={onSelect}
          open
          onClose={() => {}}
        />,
      )
    })

    await screen.findByText('parent')
    const pathInput = await screen.findByLabelText<HTMLInputElement>('目录路径')
    await user.type(pathInput, '/repo/parent/sub')
    await screen.findByText(/实际工作目录扩大至项目根 \/repo\/parent/)
    await screen.findByText(/发现同名失效项目/)

    // Clicking "选择重连" targets ws_stale without auto-merging, and blocked_owned_by_other disables relink.
    await user.click(screen.getByRole('button', { name: '选择重连' }))
    await screen.findByText(/目标路径已属于「Other」（ws_other），禁止改绑/)
    expect(screen.getByRole('button', { name: '重连到上述路径' }).hasAttribute('disabled')).toBe(true)

    // Switch to create mode and verify create_resolution_changed offers "打开已有目录".
    await user.click(screen.getByRole('radio', { name: '新建项目文件夹' }))
    await user.clear(pathInput)
    await user.type(pathInput, '/repo')
    await user.type(screen.getByLabelText('新文件夹名称'), 'new-dir')
    await screen.findByText(/预计归属/)
    await user.click(screen.getByRole('button', { name: '确认创建并打开' }))
    await screen.findByText(/目录已创建，但实际项目根或归属与预览时不同/)
    expect(screen.getByRole('button', { name: '打开已有目录' })).toBeDefined()
  })

  it('calls onWorkspaceRemoved instead of selecting items[0] when removing active workspace, and shows busy reasons', async () => {
    const { ApiError } = await import('../api/client')
    const onSelect = vi.fn(async () => true)
    const onWorkspaceRemoved = vi.fn()
    let failFirst = true
    let currentItems = [
      { ...entry('ws_unavailable', 'Dead'), available: false },
      entry('ws_active', 'Active'),
    ]
    const manageWorkspace = vi.fn(async (wid: string, action: string) => {
      if (action === 'remove' && failFirst) {
        failFirst = false
        throw new ApiError(503, 'busy', 'busy', null, [], false, null, {
          reasons: [{ code: 'queued_inputs', count: 2 }, { code: 'another_writer' }],
        })
      }
      currentItems = currentItems.filter(w => w.workspace_id !== wid)
      return { workspace: entry(wid, 'Active'), revision: 5, disposition: 'accepted' }
    })
    const client = {
      workspaces: async () => ({ items: currentItems, revision: 4, receipt_owner_id: 'ws_active' }),
      manageWorkspace,
    } as unknown as ApiClient

    act(() => {
      root.render(
        <WorkspaceManagerDialog
          client={client}
          selected="ws_active"
          onSelect={onSelect}
          onWorkspaceRemoved={onWorkspaceRemoved}
          initialTarget="ws_active"
          open
          onClose={() => {}}
        />,
      )
    })

    await screen.findByText(/重连与移除均保留磁盘文件和原有对话历史/)
    fireEvent.click(screen.getByRole('button', { name: '从列表移除' }))
    await screen.findByText(/存在 2 条排队待处理输入/)
    expect(onWorkspaceRemoved).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: '从列表移除' }))
    await waitFor(() => expect(onWorkspaceRemoved).toHaveBeenCalledTimes(1))
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('reconciles lost workspace register via /v1/workspaces/command-receipt and supports post-refresh recovery panel', async () => {
    const { ApiError } = await import('../api/client')
    const user = userEvent.setup()
    const mem = new Map<string, string>()
    const safeStorage = new SafeStorage('session', () => ({
      get length() { return mem.size },
      clear: () => mem.clear(),
      key: i => [...mem.keys()][i] ?? null,
      getItem: k => mem.get(k) ?? null,
      setItem: (k, v) => { mem.set(k, v) },
      removeItem: k => { mem.delete(k) },
    }))
    const pendingOps1 = new PendingOperationsStore({ storage: safeStorage })
    const receiptCalls: Array<Record<string, unknown>> = []
    const commandReceipt = vi.fn()
    let registered = false
    const workspaceCommandReceipt = vi.fn(async (body: Record<string, unknown>) => {
      receiptCalls.push(body)
      registered = true
      return {
        found: true,
        matched: true,
        receipt: {
          command_id: String(body.command_id),
          operation: 'workspace_register',
          result_kind: 'workspace',
          result_id: 'ws_recovered',
          created_at: '2026-12-10T00:00:00Z',
        },
      }
    })
    const client = {
      workspaces: async () => ({
        items: registered ? [entry('ws_recovered', 'Recovered')] : [],
        revision: registered ? 2 : 1,
        receipt_owner_id: 'owner_tab_1',
      }),
      directories: async () => ({ path: '', roots: [], items: [] }),
      resolveWorkspace: async () => ({
        action: 'open',
        outcome: 'new_root',
        canonical_path: '/repo/recovered',
        resolved_root: '/repo/recovered',
        predicted: true,
        scope_widened: false,
        revision: 1,
        directory_token: 'tok_rec_1',
        matched_workspace: null,
        owner_workspace: null,
        stale_similar_workspaces: [],
      }),
      registerWorkspace: async () => {
        throw new ApiError(500, 'unavailable', 'response lost')
      },
      workspaceCommandReceipt,
      commandReceipt,
    } as unknown as ApiClient

    // 1. Response loss on submitRegister reconciles immediately via /v1/workspaces/command-receipt (never /commands/{id}).
    act(() => {
      root.render(
        <WorkspaceManagerDialog
          client={client}
          selected={null}
          onSelect={async () => true}
          pendingOperations={pendingOps1}
          activeCoreInstanceId="core_1"
          open
          onClose={() => {}}
        />,
      )
    })

    const pathInput = await screen.findByLabelText<HTMLInputElement>('目录路径')
    await user.type(pathInput, '/repo/recovered')
    await screen.findByText(/实际项目根/)
    await user.click(screen.getByRole('button', { name: '确认打开项目' }))

    await waitFor(() => expect(workspaceCommandReceipt).toHaveBeenCalledTimes(1))
    expect(commandReceipt).not.toHaveBeenCalled()
    expect(receiptCalls[0]).toMatchObject({
      receipt_owner_id: 'owner_tab_1',
      operation: 'workspace_register',
    })
    await screen.findByText(/已确认工作区「Recovered」/)

    // 2. Simulate tab refresh (fresh component mount + new PendingOperationsStore from SafeStorage, zero RAM payload).
    act(() => { root.unmount() })
    root = createRoot(container)
    registered = false
    pendingOps1.recordWorkspaceOp({
      coreInstanceId: 'core_1',
      receiptOwnerId: 'owner_tab_1',
      operation: 'register_open',
      commandId: 'cmd_ws_after_refresh',
      expectedRevision: 1,
    })
    const pendingOpsAfterRefresh = new PendingOperationsStore({ storage: safeStorage })
    expect(pendingOpsAfterRefresh.getTransientWorkspacePayload({
      coreInstanceId: 'core_1',
      receiptOwnerId: 'owner_tab_1',
      operation: 'register_open',
      commandId: 'cmd_ws_after_refresh',
    })).toBeUndefined()

    act(() => {
      root.render(
        <WorkspaceManagerDialog
          client={client}
          selected={null}
          onSelect={async () => true}
          pendingOperations={pendingOpsAfterRefresh}
          activeCoreInstanceId="core_1"
          open
          onClose={() => {}}
        />,
      )
    })

    await screen.findByText('存在未确认的工作区管理操作')
    expect(screen.queryByRole('button', { name: '核对管理回执' })).toBeNull()

    // Re-entering path enables safe verification via POST /v1/workspaces/command-receipt.
    await user.clear(await screen.findByLabelText<HTMLInputElement>('目录路径'))
    await user.type(screen.getByLabelText<HTMLInputElement>('目录路径'), '/repo/recovered')
    await user.click(screen.getByRole('button', { name: '核对管理回执' }))

    await waitFor(() => expect(workspaceCommandReceipt).toHaveBeenCalledTimes(2))
    expect(commandReceipt).not.toHaveBeenCalled()
    expect(receiptCalls[1]).toMatchObject({
      receipt_owner_id: 'owner_tab_1',
      command_id: 'cmd_ws_after_refresh',
      operation: 'workspace_register',
      payload: { command_id: 'cmd_ws_after_refresh', action: 'open', path: '/repo/recovered' },
    })
  })
})
