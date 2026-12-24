// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../api/client'
import { PendingOperationsStore } from '../state/pendingOperations'
import { SafeStorage } from '../state/storage'
import { DraftStorage } from '../state/chat'
import type { AppLocation } from '../state/navigation'
import { SidebarStore } from '../state/sidebar'
import { WorkspaceSidebar } from './Sidebar'

/** Empty-workspace backend; loadAll settles without further calls. */
function makeStore() {
  const fetchImpl: typeof fetch = async () =>
    new Response(JSON.stringify({ items: [], revision: 0 }), { status: 200 })
  return new SidebarStore(new ApiClient({ baseUrl: '', token: '', fetchImpl }), { storage: null })
}

describe('WorkspaceSidebar main navigation', () => {
  let container: HTMLDivElement
  let root: Root
  let navigated: AppLocation[]
  let selected: [string, string][]

  const render = async (location: AppLocation = { kind: 'chat' }, store = makeStore()) => {
    navigated = []
    selected = []
    await act(async () => {
      root.render(
        <WorkspaceSidebar
          store={store}
          activeWorkspaceId={null}
          activeSessionId={null}
          connection="live"
          pendingApprovals={0}
          location={location}
          onNavigate={target => navigated.push(target)}
          onSelectSession={(workspaceId, sessionId) => { selected.push([workspaceId, sessionId]) }}
          onCreateSession={() => Promise.resolve()}
          onCollapse={() => {}}
          onSwitchWorkspace={() => {}}
        />,
      )
    })
  }

  beforeEach(() => {
    // jsdom lacks the dialog API used by WorkspaceManagerDialog.
    if (typeof HTMLDialogElement.prototype.showModal !== 'function') {
      HTMLDialogElement.prototype.showModal = function showModal() {}
      HTMLDialogElement.prototype.close = function close() {}
    }
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    sessionStorage.clear()
  })

  it('refreshes expanded draft management when the outer menu reopens', async () => {
    const drafts = new DraftStorage(sessionStorage)
    drafts.write('ws_a', 'draft_original', '初稿 Alpha')
    await render()
    const user = userEvent.setup()
    const summary = screen.getByLabelText('更多选项')
    await user.click(summary)
    await user.click(screen.getByRole('button', {name:'草稿管理'}))
    expect(screen.getByText(/初稿 Alpha/)).toBeDefined()
    await user.click(document.body)
    expect(summary.closest('details')?.open).toBe(false)
    drafts.write('ws_a', 'draft_original', '更新 Beta')
    await user.click(summary)
    expect(await screen.findByText(/更新 Beta/)).toBeDefined()
    expect(screen.queryByText(/初稿 Alpha/)).toBeNull()

    // Browsers can coalesce close + reopen into a single open toggle.
    fireEvent.pointerDown(document.body)
    drafts.write('ws_a', 'draft_original', '再次更新 Gamma')
    fireEvent.click(summary)
    expect(await screen.findByText(/再次更新 Gamma/)).toBeDefined()
    expect(screen.queryByText(/更新 Beta/)).toBeNull()
  })

  it('opens a saved local draft with its original workspace and draft ID', async () => {
    const drafts = new DraftStorage(sessionStorage)
    drafts.write('ws_a', 'draft_original', '未发送原文')
    await render()
    const user = userEvent.setup()
    await user.click(screen.getByLabelText('更多选项'))
    await user.click(screen.getByRole('button', {name: '草稿管理'}))
    expect(screen.getByText(/未发送原文/)).toBeDefined()
    await user.click(screen.getByRole('button', {name: '继续编辑'}))
    expect(selected).toEqual([['ws_a', 'draft_original']])
  })

  it.each([['仅看已归档', '已归档', 'archived'], ['显示执行会话', '执行会话', 'includeExecution']] as const)(
    'shows and clears the %s filter after closing search', async (label, indicator, flag) => {
      const store = makeStore()
      await render({kind:'chat'}, store)
      const user = userEvent.setup()
      await user.click(screen.getByRole('button', {name:'搜索对话'}))
      await user.click(screen.getByLabelText('筛选会话'))
      await user.click(screen.getByRole('checkbox', {name:label}))
      await user.click(screen.getByRole('button', {name:'搜索对话'}))
      expect(screen.queryByRole('textbox', {name:'搜索对话'})).toBeNull()
      expect(screen.getByText(`筛选：${indicator}`)).toBeTruthy()
      expect(store.getState()[flag]).toBe(true)
      await user.click(screen.getByRole('button', {name:'清除筛选'}))
      expect(store.getState()[flag]).toBe(false)
      expect(screen.queryByText(`筛选：${indicator}`)).toBeNull()
    },
  )

  it('dismisses the filter popover on an outside pointer press', async () => {
    await render()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', {name:'搜索对话'}))
    const summary = screen.getByLabelText('筛选会话')
    await user.click(summary)
    expect(summary.closest('details')?.open).toBe(true)
    fireEvent.pointerDown(screen.getByRole('button', {name:'收起侧栏'}))
    expect(summary.closest('details')?.open).toBe(false)
  })

  it('offers a Chinese error and retries the failed workspace registry', async () => {
    const load = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({error:{code:'offline', message:'raw upstream failure'}}, {status:500}))
      .mockResolvedValueOnce(Response.json({items:[], revision:0}))
    const store = new SidebarStore(new ApiClient({baseUrl:'', token:'', fetchImpl:load}))
    await render({kind:'chat'}, store)
    const error = screen.getByRole('alert')
    expect(error.textContent).toContain('工作区加载失败')
    expect(error.textContent).not.toContain('raw upstream failure')
    await userEvent.setup().click(within(error).getByRole('button', {name:'重试'}))
    expect(load).toHaveBeenCalledTimes(2)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('shows the loaded count and disables load-more while the request is pending', async () => {
    const rows = Array.from({length:5}, (_, index) => ({
      session_id:`ses_${index}`, lifecycle:'active', health:'ok', created_at:'2026-09-08',
      updated_at:'2026-09-08', current_task_run_id:null, parent_session_id:null,
    }))
    let complete!: (value: Response) => void
    let reads = 0
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl:async input => {
      if (String(input).endsWith('/workspaces')) return Response.json({
        items:[{workspace_id:'ws_a', display_name:'A', path:'/tmp/a', available:true}], revision:0,
      })
      if (++reads === 1) return Response.json({sessions:rows, next_cursor:'more'})
      return new Promise(resolve => {complete = resolve})
    }})
    await render({kind:'chat'}, new SidebarStore(client))
    const button = screen.getByRole('button', {name:'显示更多（已载入 5+）'})
    await act(async () => fireEvent.click(button))
    expect(button).toHaveProperty('disabled', true)
    fireEvent.click(button)
    expect(reads).toBe(2)
    await act(async () => complete(Response.json({sessions:rows, next_cursor:null})))
    expect(screen.queryByRole('button', {name:/显示更多/})).toBeNull()
  })

  it('keeps the internal storage key out of draft management', async () => {
    const drafts = new DraftStorage(sessionStorage)
    drafts.write('ws_a', 'draft_original', '未发送原文')
    await render()
    const user = userEvent.setup()
    await user.click(screen.getByLabelText('更多选项'))
    await user.click(screen.getByRole('button', {name:'草稿管理'}))
    expect(screen.queryByTitle(drafts.key('ws_a', 'draft_original'))).toBeNull()
  })

  it('shows a recoverable clipboard error in draft management', async () => {
    new DraftStorage(sessionStorage).write('ws_a', 'draft_original', '未发送原文')
    await render()
    const user = userEvent.setup()
    const clipboard = vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValueOnce(new Error('denied'))
    try {
      await user.click(screen.getByLabelText('更多选项'))
      await user.click(screen.getByRole('button', {name:'草稿管理'}))
      await user.click(screen.getByRole('button', {name:'复制草稿'}))
      expect(clipboard).toHaveBeenCalledWith('未发送原文')
      expect(await screen.findByRole('button', {name:/复制失败/})).toBeTruthy()
    } finally { clipboard.mockRestore() }
  })

  it('renders the flat workbench navigation buttons above the workspace tree', async () => {
    await render()
    expect(screen.getByRole('navigation', { name: '快捷导航' })).toBeDefined()
    expect(screen.getByRole('button', { name: '新对话' })).toBeDefined()
    expect(screen.getByRole('button', { name: '项目知识与偏好' })).toBeDefined()
    expect(screen.getByRole('button', { name: '技能与 MCP 工具' })).toBeDefined()
    expect(screen.getByRole('button', { name: '工作流模板' })).toBeDefined()
    expect(screen.queryByRole('button', { name: '文件编辑器' })).toBeNull()
    expect(screen.queryByRole('button', { name: '运行观察' })).toBeNull()
    // Sub-items are no longer in the sidebar.
    expect(screen.queryByRole('button', { name: '项目画像' })).toBeNull()
    expect(screen.queryByRole('button', { name: '行为偏好' })).toBeNull()
    expect(screen.queryByRole('button', { name: '知识库' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Skills' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'MCP 服务' })).toBeNull()
    expect(screen.queryByRole('button', { name: '项目文件' })).toBeNull()
    // Tree stays below the nav.
    expect(screen.getByRole('navigation', { name: '工作区与会话' })).toBeDefined()
  })

  it('routes every entry through onNavigate with the target location', async () => {
    const user = userEvent.setup()
    await render()
    const cases: [string, AppLocation][] = [
      ['项目知识与偏好', { kind: 'knowledge', section: 'profile' }],
      ['技能与 MCP 工具', { kind: 'tools', section: 'catalog' }],
      ['工作流模板', { kind: 'editor', target: 'workflows' }],
      ['设置', { kind: 'settings', section: 'providers' }],
    ]
    for (const [name, expected] of cases) {
      await user.click(screen.getByRole('button', { name }))
      expect(navigated.at(-1)).toEqual(expected)
    }
    expect(navigated).toHaveLength(cases.length)
  })

  it('marks the current section with aria-current', async () => {
    await render({ kind: 'knowledge', section: 'preferences' })
    expect(screen.getByRole('button', { name: '项目知识与偏好' }).getAttribute('aria-current')).toBe('page')
    expect(screen.getByRole('button', { name: '技能与 MCP 工具' }).getAttribute('aria-current')).toBeNull()
    expect(screen.getByRole('button', { name: '工作流模板' }).getAttribute('aria-current')).toBeNull()
  })

  it('restores explicit tools section when preferredToolsSection is set and toggles management group', async () => {
    const user = userEvent.setup()
    const store = makeStore()
    navigated = []
    await act(async () => {
      root.render(
        <WorkspaceSidebar
          store={store}
          activeWorkspaceId="ws_1"
          activeSessionId={null}
          connection="live"
          pendingApprovals={0}
          location={{ kind: 'chat' }}
          preferredToolsSection="skills"
          onNavigate={target => navigated.push(target)}
          onSelectSession={() => {}}
          onCreateSession={() => Promise.resolve()}
          onCollapse={() => {}}
          onSwitchWorkspace={() => {}}
        />,
      )
    })
    await user.click(screen.getByRole('button', { name: '技能与 MCP 工具' }))
    expect(navigated.at(-1)).toEqual({ kind: 'tools', section: 'skills' })

    const groupToggle = screen.getByRole('button', { name: '项目管理' })
    expect(groupToggle.getAttribute('aria-expanded')).toBe('true')
    await user.click(groupToggle)
    expect(groupToggle.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('button', { name: '项目知识与偏好' })).toBeNull()
  })

  it('keeps drafts in the overflow popover and no longer opens theme or maintenance', async () => {
    const user = userEvent.setup()
    navigated = []
    const store = makeStore()
    await act(async () => {
      root.render(
        <WorkspaceSidebar
          store={store}
          activeWorkspaceId={null}
          activeSessionId={null}
          connection="live"
          pendingApprovals={0}
          location={{ kind: 'chat' }}
          onNavigate={target => navigated.push(target)}
          onSelectSession={() => {}}
          onCreateSession={() => Promise.resolve()}
          onCollapse={() => {}}
          onSwitchWorkspace={() => {}}
        />,
      )
    })
    await user.click(screen.getByTitle('更多选项（草稿管理）'))
    expect(screen.queryByRole('group', { name: '外观主题' })).toBeNull()
    expect(screen.queryByRole('button', { name: '状态与维护' })).toBeNull()
    expect(screen.queryByRole('button', { name: '模型设置' })).toBeNull()
    expect(screen.getByRole('button', { name: '草稿管理' })).toBeDefined()
  })

  it('02.2: states search scope, marks active project & session with aria-current and text, and switches projects via keyboard', async () => {
    const user = userEvent.setup()
    const switched: string[] = []
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/workspaces')) {
          return Response.json({
            items: [
              { workspace_id: 'ws_a', display_name: '项目甲', path: '/tmp/a', available: true },
              { workspace_id: 'ws_b', display_name: '项目乙', path: '/tmp/b', available: true },
            ],
            revision: 1,
          })
        }
        const isB = url.includes('/workspaces/ws_b/')
        return Response.json({
          sessions: [
            isB
              ? {
                  session_id: 'ses_b1',
                  lifecycle: 'active',
                  health: 'ok',
                  created_at: '2026-12-10T00:00:00Z',
                  updated_at: '2026-12-10T00:00:00Z',
                  current_task_run_id: null,
                  parent_session_id: null,
                  metadata: { title: '乙项目会话', pinned: false, revision: 1 },
                }
              : {
                  session_id: 'ses_a1',
                  lifecycle: 'active',
                  health: 'ok',
                  created_at: '2026-12-10T00:00:00Z',
                  updated_at: '2026-12-10T00:00:00Z',
                  current_task_run_id: null,
                  parent_session_id: null,
                  metadata: { title: '首条会话', pinned: false, revision: 1 },
                },
          ],
          next_cursor: null,
        })
      },
    })
    const store = new SidebarStore(client, { storage: null })
    await store.loadAll()

    await act(async () => {
      root.render(
        <WorkspaceSidebar
          store={store}
          activeWorkspaceId="ws_a"
          activeSessionId="ses_a1"
          connection="live"
          pendingApprovals={0}
          location={{ kind: 'chat' }}
          onNavigate={() => {}}
          onSelectSession={() => {}}
          onCreateSession={() => Promise.resolve()}
          onCollapse={() => {}}
          onSwitchWorkspace={id => switched.push(id)}
        />,
      )
    })

    const wsAButton = screen.getByRole('button', { name: /^项目甲/ })
    const wsBButton = screen.getByRole('button', { name: /^项目乙/ })
    expect(wsAButton.getAttribute('aria-current')).toBe('true')
    expect(wsAButton.textContent).toContain('当前')
    expect(wsBButton.getAttribute('aria-current')).toBeNull()

    const sesButton = screen.getByRole('button', { name: /^首条会话/ })
    expect(sesButton.getAttribute('aria-current')).toBe('true')
    expect(sesButton.textContent).toContain('当前')

    // Search explicitly indicates global-project scope and keeps clearable filter after selecting a result.
    const selected: string[] = []
    await act(async () => {
      root.render(
        <WorkspaceSidebar
          store={store}
          activeWorkspaceId="ws_a"
          activeSessionId="ses_a1"
          connection="live"
          pendingApprovals={0}
          location={{ kind: 'chat' }}
          onNavigate={() => {}}
          onSelectSession={(_, id) => selected.push(id)}
          onCreateSession={() => Promise.resolve()}
          onCollapse={() => {}}
          onSwitchWorkspace={id => switched.push(id)}
        />,
      )
    })
    await user.click(screen.getByRole('button', { name: '搜索对话' }))
    expect(screen.getByPlaceholderText('搜索标题或会话 ID…')).toBeDefined()
    expect(screen.getByText('范围：全部已打开项目的对话')).toBeDefined()
    const archivedCheckbox = screen.getByLabelText<HTMLInputElement>('仅看已归档')
    await user.click(archivedCheckbox)
    expect(screen.getByText('筛选：已归档')).toBeDefined()
    await user.click(screen.getByRole('button', { name: /^乙项目会话/ }))
    expect(selected).toEqual(['ses_b1'])
    expect(screen.getByText('筛选：已归档')).toBeDefined()
    await user.click(screen.getByRole('button', { name: '搜索对话' }))
    expect(screen.getByRole('button', { name: '清除筛选' })).toBeDefined()
    await user.click(screen.getByRole('button', { name: '清除筛选' }))
    expect(screen.queryByRole('button', { name: '清除筛选' })).toBeNull()

    // Keyboard arrow + Enter switches workspace project.
    const wsAButtonNow = screen.getByRole('button', { name: /^项目甲/ })
    wsAButtonNow.focus()
    await user.keyboard('{ArrowDown}{ArrowDown}{Enter}')
    expect(switched).toEqual(['ws_b'])
  })

  it('fetches sessionActions on menu open for target workspace, cancels cross-workspace task, and handles task_cancelled_archive_pending', async () => {
    const user = userEvent.setup()
    const requests: Array<{ url: string; method: string; body?: unknown }> = []
    let archiveAttempts = 0
    const precondition = {
      session_id: 'ses_b1',
      updated_at: '2026-12-10T01:00:00Z',
      end_record_id: 'rec_b1',
    }
    const baseSessionB = {
      session_id: 'ses_b1',
      lifecycle: 'active' as const,
      health: 'ok' as const,
      created_at: '2026-12-10T00:00:00Z',
      updated_at: '2026-12-10T00:10:00Z',
      current_task_run_id: 'task_b1' as string | null,
      parent_session_id: null,
      metadata: { title: '乙项目待办', pinned: false, revision: 1 },
    }
    let sessionB = { ...baseSessionB }

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        const method = init?.method ?? 'GET'
        const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined
        requests.push({ url, method, body })
        if (url.endsWith('/v1/workspaces')) {
          return Response.json({
            items: [
              { workspace_id: 'ws_a', path: '/tmp/a', display_name: '项目甲', available: true },
              { workspace_id: 'ws_b', path: '/tmp/b', display_name: '项目乙', available: true },
            ],
            revision: 1,
          })
        }
        if (url.includes('/v1/workspaces/ws_a/sessions') && !url.includes('/ses_')) {
          return Response.json({ sessions: [], next_cursor: null })
        }
        if (url.includes('/v1/workspaces/ws_b/sessions') && !url.includes('/ses_b1')) {
          return Response.json({ sessions: [sessionB], next_cursor: null })
        }
        if (url.endsWith('/v1/workspaces/ws_b/sessions/ses_b1/actions')) {
          return Response.json({
            session: { ...sessionB, last_record_id: 'rec_b1' },
            metadata: sessionB.metadata,
            current_task: sessionB.current_task_run_id
              ? {
                  task_run_id: 'task_b1',
                  session_id: 'ses_b1',
                  purpose: 'user',
                  status: 'ready_for_acceptance',
                  attempt: 1,
                  row_version: 7,
                  created_at: '2026-12-10T00:00:00Z',
                  updated_at: '2026-12-10T00:10:00Z',
                  accepted_at: null,
                  closed_at: null,
                  cancellable: true,
                }
              : null,
            driving: false,
            queued_input_count: 0,
            is_user_session: true,
            active_workflow_runs: [],
            actions: {
              archive: sessionB.current_task_run_id
                ? { allowed: true, mode: 'cancel_task_first', reasons: ['cancellable_task'], health_warning: null }
                : { allowed: true, mode: 'direct', reasons: [], health_warning: null },
              unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'], health_warning: null },
              fork: { allowed: true, mode: 'direct', reasons: [], health_warning: null },
            },
          })
        }
        if (url.endsWith('/v1/workspaces/ws_b/tasks/task_b1/cancel')) {
          expect(body.archive_guard).toEqual({
            session_id: sessionB.session_id,
            expected_updated_at: sessionB.updated_at,
            expected_end_record_id: 'rec_b1',
          })
          sessionB = { ...sessionB, current_task_run_id: null, updated_at: precondition.updated_at }
          return Response.json({ result: { task: { task_run_id: 'task_b1', row_version: 8 }, archive_precondition: precondition } })
        }
        if (url.endsWith('/v1/workspaces/ws_b/sessions/ses_b1/archive')) {
          archiveAttempts += 1
          if (archiveAttempts === 1) {
            return Response.json({ error: { code: 'unavailable', message: 'lost' } }, { status: 500 })
          }
          sessionB = { ...sessionB, lifecycle: 'archived' as unknown as 'active' }
          return Response.json({ session: sessionB, disposition: 'applied' })
        }
        if (url.includes('/v1/workspaces/ws_b/commands/')) {
          return Response.json({ found: false, receipt: null })
        }
        return new Response(null, { status: 404 })
      },
    })

    const store = new SidebarStore(client, { storage: null })
    await store.loadAll()
    const mem = new Map<string, string>()
    const pendingOps = new PendingOperationsStore({
      storage: new SafeStorage('session', () => ({
        get length() { return mem.size },
        clear: () => mem.clear(),
        key: i => [...mem.keys()][i] ?? null,
        getItem: k => mem.get(k) ?? null,
        setItem: (k, v) => { mem.set(k, v) },
        removeItem: k => { mem.delete(k) },
      })),
    })

    await act(async () => {
      root.render(
        <WorkspaceSidebar
          store={store}
          activeWorkspaceId="ws_a"
          activeSessionId={null}
          connection="live"
          pendingApprovals={0}
          location={{ kind: 'chat' }}
          pendingOperations={pendingOps}
          activeCoreInstanceId="core_1"
          onNavigate={() => {}}
          onSelectSession={() => {}}
          onCreateSession={() => Promise.resolve()}
          onCollapse={() => {}}
          onSwitchWorkspace={() => {}}
        />,
      )
    })

    // Zero sessionActions fetches before menu opens.
    expect(requests.some(r => r.url.endsWith('/actions'))).toBe(false)

    await user.click(screen.getByLabelText('会话操作：乙项目待办'))
    await waitFor(() => expect(screen.getByText('当前任务状态：待验收')).toBeDefined())
    expect(requests.some(r => r.url.endsWith('/v1/workspaces/ws_b/sessions/ses_b1/actions'))).toBe(true)

    await user.click(screen.getByRole('button', { name: '结束当前任务并归档' }))
    await user.click(screen.getByRole('button', { name: '确认停止任务并归档' }))

    await waitFor(() => expect(screen.getByText('任务已取消，对话尚未归档')).toBeDefined())
    expect(requests.filter(r => r.url.endsWith('/v1/workspaces/ws_b/tasks/task_b1/cancel'))).toHaveLength(1)
    expect(requests.some(r => r.url.includes('/v1/workspaces/ws_a/tasks/'))).toBe(false)

    await user.click(screen.getByRole('button', { name: '重试归档' }))
    await waitFor(() => expect(archiveAttempts).toBe(2))
    expect(requests.filter(r => r.url.endsWith('/v1/workspaces/ws_b/tasks/task_b1/cancel'))).toHaveLength(1)
  })

  it('shows unavailable/staleWithError/orderStale, suppresses global no-match on errors, and locates hidden active session', async () => {
    const user = userEvent.setup()
    let failA = false
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/v1/workspaces')) {
          return Response.json({
            items: [
              { workspace_id: 'ws_a', path: '/tmp/a', display_name: '项目甲', available: true },
              { workspace_id: 'ws_b', path: '/tmp/b', display_name: '项目乙', available: false },
            ],
            revision: 1,
          })
        }
        if (url.includes('/locate')) {
          return Response.json({
            found: true,
            matches_filter: false,
            conflicting_filters: ['archived'],
            index: 0,
            window_offset: 0,
            window_index: 0,
            session: {
              session_id: 'ses_a1', lifecycle: 'active', health: 'ok',
              created_at: '2026-12-10T00:00:00Z', updated_at: '2026-12-10T00:00:00Z',
              current_task_run_id: null, parent_session_id: null,
              metadata: { title: '目标会话', pinned: false, revision: 1 },
            },
          })
        }
        if (url.includes('archived=true')) {
          return failA ? new Response(null, { status: 500 }) : Response.json({ sessions: [], next_cursor: null })
        }
        if (failA) return new Response(null, { status: 500 })
        return Response.json({
          sessions: [{
            session_id: 'ses_a1', lifecycle: 'active', health: 'ok',
            created_at: '2026-12-10T00:00:00Z', updated_at: '2026-12-10T00:00:00Z',
            current_task_run_id: null, parent_session_id: null,
            metadata: { title: '目标会话', pinned: false, revision: 1 },
          }],
          next_cursor: null,
        })
      },
    })
    const store = new SidebarStore(client, { storage: null })
    const selectSpy = vi.fn()
    await act(async () => {
      root.render(
        <WorkspaceSidebar
          store={store}
          activeWorkspaceId="ws_a"
          activeSessionId="ses_a1"
          connection="live"
          pendingApprovals={0}
          location={{ kind: 'chat' }}
          onNavigate={() => {}}
          onSelectSession={selectSpy}
          onCreateSession={() => Promise.resolve()}
          onCollapse={() => {}}
          onSwitchWorkspace={() => {}}
        />,
      )
    })
    await waitFor(() => expect(screen.getByText('目标会话')).toBeDefined())
    expect(screen.getByText('目录失效')).toBeDefined()

    // Same-filter refresh failure retains rows with 旧结果（刷新失败）
    failA = true
    await act(async () => { await store.refreshWorkspace('ws_a') })
    expect(screen.getByText(/旧结果（刷新失败）/)).toBeDefined()
    expect(screen.getByText('目标会话')).toBeDefined()

    // Searching with error group must NOT show global 无匹配会话
    await user.click(screen.getByRole('button', { name: '搜索对话' }))
    await user.click(screen.getByLabelText('筛选会话'))
    await user.click(screen.getByRole('checkbox', { name: '仅看已归档' }))
    await waitFor(() => expect(screen.getByText(/会话列表加载失败/)).toBeDefined())
    expect(screen.queryByText('无匹配会话')).toBeNull()

    // Active session hidden by filter exposes 在列表中定位; clicking clears conflicting filter and reveals it
    failA = false
    await user.click(screen.getByRole('button', { name: '在列表中定位' }))
    await waitFor(() => expect(screen.getByText(/已清除冲突筛选：仅看已归档/)).toBeDefined())
    expect(screen.getByText('目标会话')).toBeDefined()
    expect(selectSpy).not.toHaveBeenCalled()
  })
})
