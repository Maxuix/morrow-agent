// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'

/** Empty-registration backend: no workspaces, provider settings readable. */
function stubFetch() {
  const fetchImpl = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url === '/v1/meta') return Response.json({workspace_id:'', instance_id:'core'})
    if (url.includes('/v1/workspaces')) {
      return new Response(JSON.stringify({ items: [], revision: 0 }), { status: 200 })
    }
    if (url.includes('/v1/providers')) {
      return new Response(
        JSON.stringify({ revision: 1, active_model: null, adapters: [], presets: [], providers: [] }),
        { status: 200 },
      )
    }
    return new Response(JSON.stringify({ detail: 'not found' }), { status: 404 })
  })
  vi.stubGlobal('fetch', fetchImpl)
  return fetchImpl
}

describe('App without a workspace (N01)', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    // jsdom lacks the dialog API used by WorkspaceManagerDialog.
    if (typeof HTMLDialogElement.prototype.showModal !== 'function') {
      HTMLDialogElement.prototype.showModal = function showModal() {}
      HTMLDialogElement.prototype.close = function close() {}
    }
    window.location.hash = ''
    sessionStorage.clear()
    stubFetch()
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    vi.unstubAllGlobals()
    window.location.hash = ''
  })

  it('reaches provider settings from the no-workspace view and returns to chat', async () => {
    const user = userEvent.setup()
    act(() => {
      root.render(<App />)
    })
    // No registered workspace: the app offers the manager hint plus 模型设置.
    await waitFor(() => screen.getByText('开始使用 Morrow'))
    expect(screen.getByText('选择一个本地项目，或继续最近的工作。')).toBeDefined()
    expect(screen.queryByRole('main', { name: '模型设置' })).toBeNull()

    await user.click(screen.getByRole('button', { name: '模型设置' }))
    await waitFor(() => screen.getByRole('main', { name: '设置' }))
    expect(screen.getByRole('region', { name: '模型设置' })).toBeDefined()
    expect(screen.getByRole('heading', { name: 'Provider 与模型' })).toBeDefined()
    expect(window.location.hash).toBe('#/settings/providers')
    // The settings pane replaces the workspace prompt while it is open.
    expect(screen.queryByText('开始使用 Morrow')).toBeNull()
    await user.click(screen.getByRole('button', { name: '外观' }))
    await waitFor(() => screen.getByRole('region', { name: '外观' }))

    await user.click(screen.getByRole('button', { name: /返回对话/ }))
    await waitFor(() => screen.getByText('开始使用 Morrow'))
    expect(screen.queryByRole('region', { name: '模型设置' })).toBeNull()
    expect(window.location.hash).toBe('#/chat')
  })

  it('opens settings directly from a deep link without any workspace', async () => {
    window.location.hash = '#/settings/providers'
    act(() => {
      root.render(<App />)
    })
    await waitFor(() => screen.getByRole('main', { name: '设置' }))
    expect(screen.getByRole('region', { name: '模型设置' })).toBeDefined()
    expect(screen.getByRole('button', { name: /返回对话/ })).toBeDefined()
  })
})

describe('initial workspace directory', () => {
  afterEach(() => vi.unstubAllGlobals())

  it.each(['directory-first', 'snapshot-first', 'refresh after startup removal'])('reads the active directory once when %s', async order => {
    sessionStorage.clear()
    const afterRemoval = order === 'refresh after startup removal'
    if (afterRemoval) {
      sessionStorage.setItem('morrow.core', 'core')
      sessionStorage.setItem('morrow.workspace', 'ws_a')
    }
    let release!: () => void
    const blocked = new Promise<void>(resolve => {release = resolve})
    const registry = {items:[{workspace_id:'ws_a', path:'/tmp/a', display_name:'A', available:true}], revision:1}
    let registryReads = 0
    const directory = vi.fn(() => Response.json({sessions:[{
      session_id:'ses_a', lifecycle:'active', health:'ok', created_at:'2026-09-01T00:00:00Z',
      updated_at:'2026-09-01T00:00:00Z', current_task_run_id:null, parent_session_id:null,
      metadata:{title:'已加载目录行', pinned:false, revision:1},
    }], next_cursor:null}))
    const open = vi.fn()
    vi.stubGlobal('requestAnimationFrame', vi.fn(() => 1))
    vi.stubGlobal('matchMedia', () => ({matches:false, addEventListener:vi.fn(), removeEventListener:vi.fn()}))
    vi.stubGlobal('WebSocket', class { constructor() {open()} close() {} })
    vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/v1/meta') return Response.json({
        workspace_id:afterRemoval ? '' : 'ws_a', instance_id:'core',
      })
      if (url === '/v1/workspaces') {
        if (++registryReads > 2 && order === 'snapshot-first') await blocked
        return Response.json(registry)
      }
      if (url.endsWith('/snapshot')) {
        if (order === 'directory-first') await blocked
        return Response.json({workflow_runs:[], pending_approvals:[], cursor:0})
      }
      if (url.includes('/sessions?')) return url.includes('search=') ? directory() : Response.json({sessions:[]})
      return new Response(null, {status:404})
    })
    const app = render(<App/>)
    try {
      if (order === 'directory-first') await within(app.container).findByText('已加载目录行')
      else await waitFor(() => expect(open).toHaveBeenCalledTimes(1))
      await act(async () => release())
      const row = await within(app.container).findByRole('button', {name:/已加载目录行/})
      await waitFor(() => expect(row.getAttribute('aria-current')).toBe('true'))
      expect(open).toHaveBeenCalledTimes(1)
      expect(directory).toHaveBeenCalledTimes(1)
    } finally {
      release()
      app.unmount()
    }
  })

  it('rebuilds SyncStore on same-ID relink binding_epoch change while preserving selected session, and handles 404 / removal landings', async () => {
    const user = userEvent.setup()
    sessionStorage.clear()
    let currentItems = [
      {
        workspace_id: 'ws_a',
        path: '/tmp/a',
        display_name: 'Project A',
        available: true,
        binding_epoch: 1,
        last_used_at: null,
        git_root: null,
      },
      {
        workspace_id: 'ws_b',
        path: '/tmp/b',
        display_name: 'Project B',
        available: false,
        binding_epoch: 1,
        last_used_at: null,
        git_root: null,
      },
    ]
    let revision = 1
    let wsSnapshotCount = 0
    let relinkCalled = 0
    let session404 = false
    const openedWsSockets: string[] = []
    vi.stubGlobal('requestAnimationFrame', vi.fn(() => 1))
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
    vi.stubGlobal('WebSocket', class {
      readyState = 1
      onclose: ((ev?: unknown) => void) | null = null
      constructor(url: string) {
        if (url.includes('/events/stream')) openedWsSockets.push(url)
      }
      close() {
        this.readyState = 3
        this.onclose?.({})
      }
    })
    const makeSettings = () => ({
      effective: { model: null, generation: null, permission: 'manual' },
      sources: {
        model: { scope: 'adapter', revision: 0 },
        generation: { scope: 'adapter', revision: 0 },
        permission: { scope: 'global', revision: 1 },
      },
      documents: {
        session: { settings: { model: null, generation: null, permission: 'manual' }, revision: 1 },
        workspace: { settings: { model: null, generation: null, permission: null }, revision: 1 },
        global: { settings: { model: null, generation: null, permission: 'manual' }, revision: 1 },
      },
      permission_presets: [{ preset: 'manual', label: '手动确认', available: true, reason: null }],
    })
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core' })
      if (url === '/v1/workspaces') {
        return Response.json({ items: currentItems, revision, receipt_owner_id: 'ws_a' })
      }
      if (url === '/v1/workspaces/ws_a/capabilities') {
        return Response.json({
          interaction_protocol_version: 1,
          workspace_id: 'ws_a',
          features: { chat: { available: true }, attachments: { available: false } },
          limits: { text_chars: 8000 },
          execution_ready: true,
        })
      }
      if (url === '/v1/workspaces/ws_a/snapshot') {
        wsSnapshotCount += 1
        return Response.json({ workflow_runs: [], pending_approvals: [], cursor: 0 })
      }
      if (url === '/v1/workspaces/ws_a/sessions' || url.startsWith('/v1/workspaces/ws_a/sessions?')) {
        return Response.json({
          sessions: [
            {
              session_id: 'ses_a',
              lifecycle: 'active',
              health: 'ok',
              created_at: '2026-12-01T00:00:00Z',
              updated_at: '2026-12-01T00:00:00Z',
              current_task_run_id: null,
              parent_session_id: null,
              metadata: { title: '会话 A', pinned: false, revision: 1 },
            },
          ],
          next_cursor: null,
        })
      }
      if (url === '/v1/workspaces/ws_a/sessions/ses_a/snapshot') {
        if (session404) {
          return new Response(JSON.stringify({ error: { code: 'not_found', message: 'missing' } }), {
            status: 404,
            headers: { 'content-type': 'application/json' },
          })
        }
        return Response.json({
          stream_epoch: 'ep1',
          sequence: 0,
          timeline: { items: [], next_cursor: null },
          queue: { items: [], paused: false, revision: 1, active_agent_run_id: null },
          settings: makeSettings(),
          session: {
            session_id: 'ses_a',
            lifecycle: 'active',
            health: 'ok',
            created_at: '2026-12-01T00:00:00Z',
            updated_at: '2026-12-01T00:00:00Z',
            current_task_run_id: null,
            parent_session_id: null,
            metadata: { title: '会话 A', pinned: false, revision: 1 },
          },
        })
      }
      if (url.includes('/providers')) {
        return Response.json({ revision: 1, active_model: null, adapters: [], presets: [], providers: [] })
      }
      if (url.includes('/chat-settings') || url === '/v1/workspaces/ws_a/sessions/ses_a/settings') {
        return Response.json(makeSettings())
      }
      if (url === '/v1/workspaces/ws_a/sessions/ses_a/task-plan') {
        return Response.json({ view: null, receipts: [] })
      }
      if (url === '/v1/workspaces/ws_a/sessions/ses_a/workflow-history') {
        return Response.json({ cards: [], next_cursor: null })
      }
      if (url === '/v1/workspaces/ws_a/sessions/ses_a/checkpoints') {
        return Response.json({ checkpoints: [] })
      }
      if (url === '/v1/workspaces/resolve' && init?.method === 'POST') {
        const body = JSON.parse(String(init.body || '{}')) as { action?: string; path?: string; workspace_id?: string }
        return Response.json({
          action: body.action ?? 'relink',
          revision,
          input_path: body.path ?? '/tmp/a-moved',
          canonical_path: body.path ?? '/tmp/a-moved',
          resolved_root: body.path ?? '/tmp/a-moved',
          directory_token: 'dirv1_relink',
          git_root: null,
          predicted: false,
          outcome: 'relink_ready',
          scope_widened: false,
          requires_confirmation: false,
          confirmation_reasons: [],
          matched_workspace: null,
          target_workspace: null,
          owner_workspace: null,
          stale_similar_workspaces: [],
        })
      }
      if (url === '/v1/workspaces/ws_a/relink' && init?.method === 'POST') {
        relinkCalled += 1
        revision += 1
        currentItems = [
          { ...currentItems[0], path: '/tmp/a-moved', binding_epoch: 2 },
          currentItems[1],
        ]
        return Response.json({
          workspace: currentItems[0],
          binding_epoch: 2,
          revision,
          disposition: 'accepted',
        })
      }
      if (url === '/v1/workspaces/ws_a/remove' && init?.method === 'POST') {
        revision += 1
        currentItems = [currentItems[1]]
        return Response.json({
          workspace: null,
          binding_epoch: 3,
          revision,
          disposition: 'accepted',
        })
      }
      if (url === '/v1/workspaces/ws_b/remove' && init?.method === 'POST') {
        revision += 1
        currentItems = []
        return Response.json({
          workspace: null,
          binding_epoch: 2,
          revision,
          disposition: 'accepted',
        })
      }
      return Response.json({ items: [], events: [], has_more: false })
    })

    const app = render(<App />)
    try {
      await waitFor(() => expect(wsSnapshotCount).toBe(1))
      await waitFor(() => expect(sessionStorage.getItem('morrow.selected.ws_a')).toBe('ses_a'))

      // Simulate relink by opening manager on ws_a via the sidebar row menu.
      const summaryA = await screen.findByLabelText('工作区操作：Project A')
      await user.click(summaryA)
      await user.click(within(summaryA.closest('details')!).getByRole('button', { name: '管理工作区…' }))
      const pathInput = await screen.findByLabelText<HTMLInputElement>('目录路径')
      await user.clear(pathInput)
      await user.type(pathInput, '/tmp/a-moved')
      await user.click(screen.getByRole('button', { name: '重连到上述路径' }))
      await waitFor(() => {
        const alert = screen.queryByRole('alert')
        if (alert) throw new Error(`unexpected dialog alert: ${alert.textContent}`)
        expect(relinkCalled).toBe(1)
      })

      // binding_epoch change rebuilds SyncStore (second /snapshot) while keeping ses_a selected.
      await waitFor(() => expect(wsSnapshotCount).toBe(2))
      expect(sessionStorage.getItem('morrow.selected.ws_a')).toBe('ses_a')

      // Removing active ws_a lands on needs-selection (NOT auto-selecting unavailable ws_b).
      await user.click(screen.getByRole('button', { name: '从列表移除' }))
      await screen.findByRole('heading', { name: '选择项目' })
      expect(sessionStorage.getItem('morrow.workspace')).toBeNull()
      expect(sessionStorage.getItem('morrow.selected.ws_a')).toBeNull()
    } finally {
      app.unmount()
    }
  })

  it('clears 404 invalid session selection without auto-creating a new session', async () => {
    sessionStorage.clear()
    sessionStorage.setItem('morrow.core', 'core')
    sessionStorage.setItem('morrow.workspace', 'ws_a')
    sessionStorage.setItem('morrow.selected.ws_a', 'ses_missing')
    let createdSession = false

    const makeSettings = () => ({
      effective: { model: null, generation: null, permission: 'manual' },
      sources: {
        model: { scope: 'adapter', revision: 0 },
        generation: { scope: 'adapter', revision: 0 },
        permission: { scope: 'global', revision: 1 },
      },
      documents: {
        session: { settings: { model: null, generation: null, permission: 'manual' }, revision: 1 },
        workspace: { settings: { model: null, generation: null, permission: null }, revision: 1 },
        global: { settings: { model: null, generation: null, permission: 'manual' }, revision: 1 },
      },
      permission_presets: [{ preset: 'manual', label: '手动确认', available: true, reason: null }],
    })

    vi.stubGlobal('requestAnimationFrame', vi.fn(() => 1))
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
    vi.stubGlobal('WebSocket', class { close() {} })
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core' })
      if (url === '/v1/workspaces') {
        return Response.json({
          items: [{ workspace_id: 'ws_a', path: '/tmp/a', display_name: 'A', available: true, binding_epoch: 1 }],
          revision: 1,
        })
      }
      if (url === '/v1/workspaces/ws_a/capabilities') {
        return Response.json({
          interaction_protocol_version: 1,
          workspace_id: 'ws_a',
          features: { chat: { available: true }, attachments: { available: false } },
          limits: { text_chars: 8000 },
          execution_ready: true,
        })
      }
      if (url === '/v1/workspaces/ws_a/snapshot') {
        return Response.json({ workflow_runs: [], pending_approvals: [], cursor: 0 })
      }
      if (url === '/v1/workspaces/ws_a/sessions' && init?.method === 'POST') {
        createdSession = true
        return Response.json({})
      }
      if (url === '/v1/workspaces/ws_a/sessions' || url.startsWith('/v1/workspaces/ws_a/sessions?')) {
        return Response.json({ sessions: [], next_cursor: null })
      }
      if (url.includes('/sessions/ses_missing/')) {
        return new Response(JSON.stringify({ error: { code: 'not_found', message: 'missing' } }), {
          status: 404,
          headers: { 'content-type': 'application/json' },
        })
      }
      if (url.includes('/providers')) {
        return Response.json({ revision: 1, active_model: null, adapters: [], presets: [], providers: [] })
      }
      if (url.includes('/settings') || url.includes('/chat-settings')) return Response.json(makeSettings())
      return Response.json({ items: [], events: [], has_more: false })
    })

    const app = render(<App />)
    try {
      await screen.findByText(/原选中的对话已不存在或无权访问，已清除无效选择/)
      expect(sessionStorage.getItem('morrow.selected.ws_a')).toBeNull()
      expect(createdSession).toBe(false)
    } finally {
      app.unmount()
    }
  })
})
