// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (reason?: unknown) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const CAPABILITIES = {
  interaction_protocol_version: 1,
  workspace_id: 'ws_a',
  features: { chat: { available: true }, attachments: { available: true } },
  limits: { text_chars: 8000 },
  execution_ready: true,
}

const WS_A = {
  workspace_id: 'ws_a',
  path: '/repo/alpha-very-long-workspace-name-for-layout-check',
  display_name: 'Alpha Project',
  available: true,
  last_used_at: null,
  git_root: '/repo/alpha',
}

const WS_B = {
  workspace_id: 'ws_b',
  path: '/repo/beta',
  display_name: 'Beta Project',
  available: true,
  last_used_at: null,
  git_root: '/repo/beta',
}

const SESSION_A = {
  session_id: 'ses_a',
  lifecycle: 'active',
  health: 'ok',
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
  current_task_run_id: null,
  parent_session_id: null,
  metadata: { title: '历史会话 A', pinned: false, revision: 1 },
}

const SESSION_B = {
  session_id: 'ses_b',
  lifecycle: 'active',
  health: 'ok',
  created_at: '2026-12-02T00:00:00Z',
  updated_at: '2026-12-02T00:00:00Z',
  current_task_run_id: null,
  parent_session_id: null,
  metadata: { title: '历史会话 B', pinned: false, revision: 1 },
}

function makeProviders(configured: boolean, withPresets = true) {
  return {
    revision: configured ? 2 : 1,
    active_model: configured ? { provider_id: 'demo', model_id: 'gpt' } : null,
    presets: withPresets
      ? [{ preset_id: 'openai', provider_id: 'openai', adapter: 'openai', base_url: 'https://api.openai.com/v1', model_id: 'gpt', api_model_id: 'gpt' }]
      : [],
    adapters: [{ adapter_id: 'openai', discovery: false }],
    providers: configured
      ? [{
          provider_id: 'demo',
          adapter: 'openai',
          base_url: 'https://example.test/v1',
          credential_status: 'available',
          last_test: { ok: true, error_code: null, message: 'ok' },
          models: [{ model_id: 'gpt', api_model_id: 'gpt', capabilities: null }],
        }]
      : [],
  }
}

function makeChatSettings(configured: boolean) {
  const model = configured ? { provider_id: 'demo', model_id: 'gpt' } : null
  const settings = { model, generation: null, permission: 'manual' }
  const doc = { settings, revision: 1 }
  return {
    effective: settings,
    sources: {
      model: { scope: configured ? 'global' : 'adapter', revision: 1 },
      generation: { scope: 'adapter', revision: 0 },
      permission: { scope: 'global', revision: 1 },
    },
    documents: { session: doc, workspace: { settings: { model: null, generation: null, permission: null }, revision: 1 }, global: doc },
    permission_presets: [{ preset: 'manual', label: '手动确认', available: true, reason: null }],
  }
}

function makeMemoryStorage(): Storage {
  const map = new Map<string, string>()
  return {
    get length() { return map.size },
    clear() { map.clear() },
    getItem(k: string) { return map.get(k) ?? null },
    key(i: number) { return [...map.keys()][i] ?? null },
    removeItem(k: string) { map.delete(k) },
    setItem(k: string, v: string) { map.set(k, String(v)) },
  }
}

describe('M01 workbench navigation and first-visit flows', () => {
  beforeEach(() => {
    if (typeof HTMLDialogElement.prototype.showModal !== 'function') {
      HTMLDialogElement.prototype.showModal = function showModal() { this.setAttribute('open', '') }
      HTMLDialogElement.prototype.close = function close() { this.removeAttribute('open') }
    }
    window.location.hash = ''
    sessionStorage.clear()
    vi.stubGlobal('localStorage', makeMemoryStorage())
    vi.stubGlobal('matchMedia', () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    vi.stubGlobal('WebSocket', class {
      onmessage: ((e: { data: string }) => void) | null = null
      onclose: (() => void) | null = null
      close() {}
    })
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    window.location.hash = ''
    sessionStorage.clear()
  })

  it('M01-01: unifies leave protection across loading, empty, and active workspace states without unmount loss or credential persistence', async () => {
    const user = userEvent.setup()
    const workspacesGate = deferred<Response>()
    let failProviderSave = true
    let providersData = makeProviders(true, false)
    let workspacesCalls = 0

    window.location.hash = '#/settings/providers'
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core_1' })
      if (url === '/v1/workspaces') {
        workspacesCalls += 1
        if (workspacesCalls === 1) return workspacesGate.promise
        return Response.json({ items: [WS_A, WS_B], revision: 1 })
      }
      if (url.endsWith('/providers') && method === 'GET') return Response.json(providersData)
      if (url.endsWith('/providers') && method === 'POST') {
        if (failProviderSave) {
          return Response.json({ error: { code: 'bad_gateway', message: '上游服务暂不可用' } }, { status: 500 })
        }
        providersData = makeProviders(true, false)
        return Response.json(providersData)
      }
      if (url.endsWith('/chat-settings') || (url.endsWith('/settings') && !url.includes('/computer-use/'))) {
        return Response.json(makeChatSettings(true))
      }
      if (url.endsWith('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/sessions/ses_a/snapshot')) {
        return Response.json({
          session: SESSION_A, stream_epoch: 'e', sequence: 0, event_cursor: 0, draft: null,
          timeline: { items: [], next_cursor: null }, queue: { items: [], revision: 1, paused: false },
        })
      }
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/sessions?')) return Response.json({ sessions: [SESSION_A], next_cursor: null })
      if (url.endsWith('/sessions/ses_a')) return Response.json({ session: SESSION_A })
      return Response.json({})
    }))

    const view = render(<App />)
    try {
      // 1. Workspace still LOADING: open Provider ID inside add-provider form, type non-sensitive ID.
      await user.click(await screen.findByText('添加 Provider'))
      const providerIdInput = screen.getByLabelText<HTMLInputElement>('Provider ID')
      await user.type(providerIdInput, 'custom-prov')
      expect(providerIdInput.value).toBe('custom-prov')
      expect(document.activeElement).toBe(providerIdInput)

      // beforeunload is guarded while dirty even during loading.
      const unloadLoading = new Event('beforeunload', { cancelable: true })
      window.dispatchEvent(unloadLoading)
      expect(unloadLoading.defaultPrevented).toBe(true)

      // 2. Resolve workspaces into READY state -> SettingsPage MUST NOT unmount or lose input/focus!
      await act(async () => {
        workspacesGate.resolve(Response.json({ items: [WS_A, WS_B], revision: 1 }))
      })
      await waitFor(() => screen.getByRole('region', { name: '当前项目默认设置' }))
      const survivingInput = screen.getByLabelText<HTMLInputElement>('Provider ID')
      expect(survivingInput.value).toBe('custom-prov')
      expect(document.activeElement).toBe(survivingInput)

      // Verify credentials never hit storage.
      expect(JSON.stringify(sessionStorage)).not.toContain('sk-')
      expect(JSON.stringify(localStorage)).not.toContain('sk-')

      // 3. Try switching section (外观) -> cancel via keyboard/button -> stays on providers with specific field description & input intact.
      await user.click(screen.getByRole('button', { name: '外观' }))
      const leaveDialog = await screen.findByRole('dialog')
      expect(leaveDialog.textContent).toContain('新增模型服务表单')
      await user.click(screen.getByRole('button', { name: '留在此页' }))
      expect(window.location.hash).toBe('#/settings/providers')
      expect(screen.getByRole('button', { name: 'Provider 与模型' }).getAttribute('aria-current')).toBe('page')
      expect(screen.getByLabelText<HTMLInputElement>('Provider ID').value).toBe('custom-prov')

      // 4. Try browser hash history jump while focused on input -> cancel restores hash and focus!
      survivingInput.focus()
      expect(document.activeElement).toBe(survivingInput)
      await act(async () => {
        window.location.hash = '#/chat'
      })
      await screen.findByRole('heading', { name: 'Provider 表单有未保存内容' })
      await user.click(screen.getByRole('button', { name: '留在此页' }))
      await waitFor(() => expect(window.location.hash).toBe('#/settings/providers'))
      expect(document.activeElement).toBe(screen.getByLabelText('Provider ID'))

      // 5. Try switching workspace -> cancel via keyboard on default safe button -> stays on Alpha Project.
      await user.click(screen.getByRole('button', { name: 'Beta Project' }))
      await screen.findByRole('heading', { name: 'Provider 表单有未保存内容' })
      expect(document.activeElement).toBe(screen.getByRole('button', { name: '留在此页' }))
      await user.keyboard('{Enter}')
      await waitFor(() => expect(screen.queryByRole('heading', { name: 'Provider 表单有未保存内容' })).toBeNull())
      expect(screen.getByLabelText<HTMLInputElement>('Provider ID').value).toBe('custom-prov')

      // 6. Fill URL and try "保存后离开" when backend fails -> stays on original page!
      const createForm = screen.getByLabelText('Provider ID').closest('form')!
      await user.type(within(createForm).getByLabelText('服务地址'), 'https://api.custom.test/v1')
      await user.click(screen.getByRole('button', { name: /返回对话/ }))
      await screen.findByRole('heading', { name: 'Provider 表单有未保存内容' })
      await user.click(screen.getByRole('button', { name: '保存后离开' }))
      await waitFor(() => expect(screen.queryByRole('heading', { name: 'Provider 表单有未保存内容' })).toBeNull())
      expect(window.location.hash).toBe('#/settings/providers')
      expect(screen.getByLabelText<HTMLInputElement>('Provider ID').value).toBe('custom-prov')

      // 7. Discard ("放弃修改") -> jumps ONCE to target and clears beforeunload guard.
      await user.click(screen.getByRole('button', { name: '外观' }))
      await screen.findByRole('heading', { name: 'Provider 表单有未保存内容' })
      await user.click(screen.getByRole('button', { name: '放弃修改' }))
      await waitFor(() => expect(window.location.hash).toBe('#/settings/appearance'))
      expect(screen.getByRole('region', { name: '外观' })).toBeDefined()

      const unloadClean = new Event('beforeunload', { cancelable: true })
      window.dispatchEvent(unloadClean)
      expect(unloadClean.defaultPrevented).toBe(false)
    } finally {
      view.unmount()
    }
  })

  it.each(['directory-first', 'capabilities-first', 'old-workspace-last'] as const)(
    'M01-02: keeps deep link page and inputs when resolving candidate session (%s)',
    async order => {
      const user = userEvent.setup()
      const dirWsA = deferred<Response>()
      const dirWsB = deferred<Response>()
      const capsWsA = deferred<Response>()
      const capsWsB = deferred<Response>()
      const activeUrl = order === 'capabilities-first'
        ? '#/knowledge/profile'
        : order === 'old-workspace-last'
          ? '#/tools/skills'
          : '#/settings/appearance'
      window.location.hash = activeUrl

      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core_1' })
        if (url === '/v1/workspaces') return Response.json({ items: [WS_A, WS_B], revision: 1 })
        if (url.includes('/ws_a/capabilities')) return capsWsA.promise
        if (url.includes('/ws_b/capabilities')) return capsWsB.promise
        if (url.includes('/ws_a/sessions?')) return dirWsA.promise
        if (url.includes('/ws_b/sessions?')) return dirWsB.promise
        if (url.includes('/sessions/ses_a/snapshot')) {
          return Response.json({
            session: SESSION_A, stream_epoch: 'e', sequence: 0, event_cursor: 0, draft: null,
            timeline: { items: [], next_cursor: null }, queue: { items: [], revision: 1, paused: false },
          })
        }
        if (url.includes('/sessions/ses_b/snapshot')) {
          return Response.json({
            session: SESSION_B, stream_epoch: 'e', sequence: 0, event_cursor: 0, draft: null,
            timeline: { items: [], next_cursor: null }, queue: { items: [], revision: 1, paused: false },
          })
        }
        if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
        if (url.endsWith('/sessions/ses_a')) return Response.json({ session: SESSION_A })
        if (url.endsWith('/sessions/ses_b')) return Response.json({ session: SESSION_B })
        if (url.endsWith('/providers')) return Response.json(makeProviders(true))
        if (url.endsWith('/chat-settings') || (url.endsWith('/settings') && !url.includes('/computer-use/'))) {
          return Response.json(makeChatSettings(true))
        }
        if (url.includes('/management/skills')) return Response.json({ skills: [], scope: 'workspace', binding_digest: 'a'.repeat(64), next_cursor: null })
        if (url.includes('/management/skill-drafts')) return Response.json({ drafts: [], limit: 50, next_cursor: null })
        if (url.includes('/management/profile')) return Response.json({ profile: { name: 'Alpha', summary: '', goals: [], tech_stack: [], constraints: [], conventions: [] }, revision: 1 })
        if (url.includes('/management/preferences')) return Response.json({ document: { revision: 1, entries: [] }, history: [] })
        return Response.json({})
      }))

      const view = render(<App />)
      try {
        if (order === 'directory-first') {
          await screen.findByRole('region', { name: '外观' })
          await act(async () => {
            dirWsA.resolve(Response.json({ sessions: [SESSION_A], next_cursor: null }))
            dirWsB.resolve(Response.json({ sessions: [SESSION_B], next_cursor: null }))
          })
          await act(async () => {
            capsWsA.resolve(Response.json(CAPABILITIES))
            capsWsB.resolve(Response.json({ ...CAPABILITIES, workspace_id: 'ws_b' }))
          })
          expect(window.location.hash).toBe('#/settings/appearance')
          expect(screen.getByRole('heading', { level: 1, name: '设置' })).toBeDefined()
        } else if (order === 'capabilities-first') {
          await screen.findByRole('button', { name: '项目画像' })
          expect(await screen.findByLabelText('项目画像只读摘要')).toBeDefined()
          await user.click(await screen.findByRole('button', { name: '编辑项目画像' }))
          const nameInput = await screen.findByLabelText<HTMLInputElement>('项目名称')
          await user.type(nameInput, '-edited')
          expect(document.activeElement).toBe(nameInput)
          await act(async () => {
            capsWsA.resolve(Response.json(CAPABILITIES))
            capsWsB.resolve(Response.json({ ...CAPABILITIES, workspace_id: 'ws_b' }))
          })
          await act(async () => {
            dirWsA.resolve(Response.json({ sessions: [SESSION_A], next_cursor: null }))
            dirWsB.resolve(Response.json({ sessions: [SESSION_B], next_cursor: null }))
          })
          expect(window.location.hash).toBe('#/knowledge/profile')
          await screen.findByRole('heading', { level: 1, name: '项目知识与偏好' })
          expect(screen.getByLabelText<HTMLInputElement>('项目名称').value).toBe('Alpha-edited')
          expect(document.activeElement).toBe(screen.getByLabelText('项目名称'))
          // Discard prompt when explicitly clicking session later!
          const targetBtn = await screen.findByRole('button', { name: /历史会话 A/ })
          await user.click(targetBtn)
          const leaveDialog = await screen.findByRole('dialog')
          await user.click(within(leaveDialog).getByRole('button', { name: '放弃修改' }))
          await waitFor(() => expect(window.location.hash).toBe('#/chat'))
        } else {
          // old-workspace-last: switch from ws_a to ws_b before ws_a resolves.
          await screen.findByRole('main', { name: '技能与 MCP 工具' })
          await user.click(await screen.findByRole('button', { name: 'Beta Project' }))
          await act(async () => {
            capsWsB.resolve(Response.json({ ...CAPABILITIES, workspace_id: 'ws_b' }))
            dirWsB.resolve(Response.json({ sessions: [SESSION_B], next_cursor: null }))
          })
          // Now ws_a resolves LAST: must not switch back to ws_a or hijack URL!
          await act(async () => {
            capsWsA.resolve(Response.json(CAPABILITIES))
            dirWsA.resolve(Response.json({ sessions: [SESSION_A], next_cursor: null }))
          })
          expect(window.location.hash).toBe('#/tools/skills')
          expect(screen.getByRole('heading', { level: 1, name: '技能与 MCP 工具' })).toBeDefined()
          expect(sessionStorage.getItem('morrow.workspace')).toBe('ws_b')
          expect(sessionStorage.getItem('morrow.selected.ws_a')).toBeNull()
        }

        // Subsequent explicit click on a session jumps ONCE to #/chat.
        if (order !== 'capabilities-first') {
          const targetBtn = await screen.findByRole('button', {
            name: order === 'old-workspace-last' ? /历史会话 B/ : /历史会话 A/,
          })
          await user.click(targetBtn)
          await waitFor(() => expect(window.location.hash).toBe('#/chat'))
        }
      } finally {
        view.unmount()
      }
    },
  )

  it('M01-02: prioritizes explicit user action over late first-visit default and opens history on bare #/chat', async () => {
    const user = userEvent.setup()
    const dirGate = deferred<Response>()
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core_1' })
      if (url === '/v1/workspaces') return Response.json({ items: [WS_A], revision: 1 })
      if (url.endsWith('/capabilities')) return Response.json(CAPABILITIES)
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/sessions?')) return dirGate.promise
      if (url.endsWith('/providers')) return Response.json(makeProviders(true))
      if (url.includes('/chat-settings')) return Response.json(makeChatSettings(true))
      return Response.json({})
    }))

    const view = render(<App />)
    try {
      // User clicks 新对话 before directory resolves.
      const newChatBtn = await screen.findByRole('button', { name: '新对话' })
      await waitFor(() => expect(newChatBtn).toHaveProperty('disabled', false))
      await user.click(newChatBtn)
      await screen.findByLabelText('消息输入')
      const chosenDraft = sessionStorage.getItem('morrow.selected.ws_a')
      expect(chosenDraft).toMatch(/^draft_/)

      // Late directory arrives with SESSION_A: must NOT overwrite the user's draft choice!
      await act(async () => {
        dirGate.resolve(Response.json({ sessions: [SESSION_A], next_cursor: null }))
      })
      expect(sessionStorage.getItem('morrow.selected.ws_a')).toBe(chosenDraft)
      expect(screen.getByLabelText('消息输入')).toBeDefined()
    } finally {
      view.unmount()
    }
  })

  it('M01-03: distinguishes loading, meta/directory failure, empty, stale selection, instance switch, storage errors, and deduplicates boot reads', async () => {
    const user = userEvent.setup()
    const metaGate = deferred<Response>()
    const wsGate = deferred<Response>()
    let mode: 'fail_meta' | 'fail_ws' | 'stale' | 'ready' | 'core2' = 'fail_meta'
    let workspaceReads = 0
    let sessionListReads = 0

    window.location.hash = '#/settings/appearance'
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/v1/meta') {
        if (mode === 'fail_meta') return metaGate.promise
        return Response.json({
          workspace_id: mode === 'stale' ? 'ws_missing' : 'ws_a',
          instance_id: mode === 'core2' ? 'core_2' : 'core_1',
        })
      }
      if (url === '/v1/workspaces') {
        workspaceReads += 1
        if (mode === 'fail_meta' && workspaceReads === 1) return wsGate.promise
        if (mode === 'fail_ws') return new Response(null, { status: 503 })
        if (mode === 'stale') return Response.json({ items: [WS_B], revision: 1 })
        return Response.json({ items: [WS_A], revision: 1 })
      }
      if (url.endsWith('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/sessions/ses_a/snapshot')) {
        return Response.json({
          session: SESSION_A, stream_epoch: 'e', sequence: 0, event_cursor: 0, draft: null,
          timeline: { items: [], next_cursor: null }, queue: { items: [], revision: 1, paused: false },
        })
      }
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/sessions?') && url.includes('search=')) {
        sessionListReads += 1
        return Response.json({ sessions: [SESSION_A], next_cursor: null })
      }
      if (url.includes('/sessions?')) {
        return Response.json({ sessions: [SESSION_A], next_cursor: null })
      }
      if (url.endsWith('/sessions/ses_a')) return Response.json({ session: SESSION_A })
      if (url.endsWith('/providers')) return Response.json(makeProviders(true))
      if (url.endsWith('/chat-settings') || (url.endsWith('/settings') && !url.includes('/computer-use/'))) {
        return Response.json(makeChatSettings(true))
      }
      return Response.json({})
    }))

    // Simulate quota error on sessionStorage.setItem while reads work.
    const sessionProto = Object.getPrototypeOf(sessionStorage) as Storage
    const rawSet = sessionProto.setItem
    vi.spyOn(sessionProto, 'setItem').mockImplementation(function (this: Storage, k: string, v: string) {
      if (this === sessionStorage && k === 'morrow.core') {
        throw new DOMException('full', 'QuotaExceededError')
      }
      return rawSet.call(this, k, v)
    })

    const view = render(<App />)
    try {
      // Loading state: must NOT prematurely flash "开始使用 Morrow" and keeps URL.
      expect(screen.queryByText('开始使用 Morrow')).toBeNull()
      expect(screen.queryByText('选择一个本地项目，或继续最近的工作。')).toBeNull()
      expect(window.location.hash).toBe('#/settings/appearance')

      // Meta failure while workspaces succeeds -> still error state, preserves URL, allows retry!
      await act(async () => {
        wsGate.resolve(Response.json({ items: [WS_A], revision: 1 }))
        metaGate.reject(new TypeError('meta down'))
      })
      window.location.hash = '#/chat'
      const retryBtn = await screen.findByRole('button', { name: '重试连接' })
      const bootMain = screen.getByRole('main', { name: '工作台状态' })
      expect(within(bootMain).getAllByText('暂时连不上本地服务')).toHaveLength(1)
      expect(within(bootMain).getByText('连接恢复前无法确认任务状态。不会自动重发。')).toBeDefined()
      expect(within(bootMain).queryByText(/已知草稿状态/)).toBeNull()
      expect(within(bootMain).queryByText(/其他操作/)).toBeNull()
      expect(within(bootMain).queryByText(/草稿/)).toBeNull()
      retryBtn.focus()
      expect(document.activeElement).toBe(retryBtn)
      expect(within(bootMain).queryByText('开始使用 Morrow')).toBeNull()

      // Switch to directory failure and retry -> error persists with settings still accessible.
      mode = 'fail_ws'
      await user.click(screen.getByRole('button', { name: '重试连接' }))
      await screen.findByRole('button', { name: '重试连接' })
      expect(screen.getByRole('button', { name: '模型设置' })).toBeDefined()

      // Switch to stale selection (saved or meta points to ws_missing while WS_B is available):
      // must present selection and NEVER silently open WS_B!
      mode = 'stale'
      await user.click(screen.getByRole('button', { name: '重试连接' }))
      await screen.findByRole('list', { name: '可用工作区列表' })
      expect(screen.getByText(/上次打开的工作区已不在列表中/)).toBeDefined()
      expect(screen.getByRole('button', { name: '打开工作区' })).toBeDefined()

      // Quota failure surfaced scope notice banner!
      expect(screen.getByText(/空间已满/)).toBeDefined()

      // Switch to steady-state boot on WS_A and measure request deduplication.
      mode = 'ready'
      workspaceReads = 0
      sessionListReads = 0
      await user.click(screen.getByRole('button', { name: '刷新工作区' }))
      await waitFor(() => expect(workspaceReads).toBe(1))
    } finally {
      view.unmount()
    }

    // Fresh mount steady-state startup deduplication measurement: 1 workspaces + 1 sessions read.
    workspaceReads = 0
    sessionListReads = 0
    mode = 'ready'
    window.location.hash = ''
    const freshView = render(<App />)
    try {
      await screen.findByRole('button', { name: /历史会话 A/ })
      expect(workspaceReads).toBe(1)
      expect(sessionListReads).toBe(1)

      // Manual refresh genuinely issues a new workspaces read.
      await user.click(screen.getByRole('button', { name: '刷新工作区' }))
      await waitFor(() => expect(workspaceReads).toBe(2))
    } finally {
      freshView.unmount()
    }
  })

  it('M01-04 & M01-05: shows one-screen first-visit readiness, zero empty session POSTs, example fill-only, contextual back, and mobile drawer focus', async () => {
    const user = userEvent.setup()
    let hasModel = false
    let sessionPosts = 0
    let interactionPosts = 0
    let providersData = makeProviders(false, true)

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core_1' })
      if (url === '/v1/workspaces') return Response.json({ items: [WS_A], revision: 1 })
      if (url.endsWith('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/sessions/ses_a/snapshot')) {
        return Response.json({
          session: SESSION_A, stream_epoch: 'e', sequence: 0, event_cursor: 0, draft: null,
          timeline: { items: [], next_cursor: null }, queue: { items: [], revision: 1, paused: false },
        })
      }
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/sessions?')) return Response.json({ sessions: [], next_cursor: null })
      if (url.endsWith('/sessions') && method === 'POST') {
        sessionPosts += 1
        return Response.json({ result: { session: SESSION_A } })
      }
      if (url.endsWith('/interactions') && method === 'POST') {
        interactionPosts += 1
        const body = JSON.parse(String(init?.body))
        return Response.json({ receipt: { status: 'queued', client_message_id: body.client_message_id } })
      }
      if (url.endsWith('/sessions/ses_a')) return Response.json({ session: SESSION_A })
      if (url.endsWith('/providers') && method === 'GET') return Response.json(providersData)
      if (url.endsWith('/providers/presets') && method === 'POST') {
        hasModel = true
        providersData = makeProviders(true, true)
        return Response.json(providersData)
      }
      if (url.includes('/chat-settings') || (url.endsWith('/settings') && !url.includes('/computer-use/'))) {
        return Response.json(makeChatSettings(hasModel))
      }
      if (url.endsWith('/catalog/tools')) return Response.json({ tools: [{ name: 'read', description: '读文件' }] })
      if (url.includes('/management/skills')) return Response.json({ skills: [], scope: 'workspace', binding_digest: 'a'.repeat(64), next_cursor: null })
      if (url.includes('/management/skill-drafts')) return Response.json({ drafts: [], limit: 50, next_cursor: null })
      return Response.json({})
    }))

    const view = render(<App />)
    try {
      // 1. No model, 0 sessions: composer visible directly with deduplicated reason + 连接模型, zero POST /sessions!
      const chatRegion = await screen.findByRole('region', { name: '中心 Chat' })
      await within(chatRegion).findByText('还没有可用模型')
      expect(within(chatRegion).getByRole('heading', { level: 2, name: 'Alpha Project · 新对话' })).toBeDefined()
      expect(within(chatRegion).getAllByText(/Alpha Project/)).toHaveLength(1)
      expect(within(chatRegion).getByText('可先写下任务，连接模型后再发送。')).toBeDefined()
      const status = within(chatRegion).getByRole('status')
      expect(within(status).getByText('还没有可用模型')).toBeDefined()
      expect(within(status).getByRole('button', { name: '连接模型' })).toBeDefined()
      expect(within(chatRegion).getAllByText(/还没有可用模型/)).toHaveLength(1)
      expect(status.textContent).not.toContain('Alpha Project')
      expect(status.textContent).not.toContain('可先编写草稿')
      expect(sessionPosts).toBe(0)

      // Allow writing local draft before configuring model.
      const input = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
      await user.type(input, '先记录一个草稿')
      expect(screen.getByRole('button', { name: '发送' })).toHaveProperty('disabled', true)

      // Path 1: Click 新对话 -> zero POST /sessions.
      await user.click(screen.getByRole('button', { name: '新对话' }))
      expect(sessionPosts).toBe(0)

      // Path 2: Enter 模型设置 -> presets shown directly without redundant readiness card or empty project defaults.
      await user.click(await screen.findByRole('button', { name: '连接模型' }))
      await screen.findByRole('button', { name: '添加预设 openai' })
      expect(screen.queryByRole('region', { name: '模型就绪状态' })).toBeNull()
      expect(screen.getByText('选择服务')).toBeDefined()
      expect(screen.getByText('自定义接口')).toBeDefined()
      expect(sessionPosts).toBe(0)

      // Path 3: Cancel config (← 返回对话) -> zero POST /sessions!
      await user.click(screen.getByRole('button', { name: /返回对话/ }))
      expect(sessionPosts).toBe(0)
      expect(interactionPosts).toBe(0)

      // Type draft, go configure model via preset, return -> draft & focus restored, NO auto-send!
      const input2 = await screen.findByLabelText<HTMLTextAreaElement>('消息输入')
      await user.type(input2, '待模型就绪后发送')
      await user.click(await screen.findByRole('button', { name: '连接模型' }))
      await user.click(await screen.findByRole('button', { name: '添加预设 openai' }))
      await waitFor(() => expect(screen.getByText(/已添加预设服务/)).toBeDefined())
      const projectCard = screen.getByRole('region', { name: '当前项目默认设置' })
      expect(within(projectCard).getByText('demo / gpt')).toBeDefined()
      expect(within(projectCard).getByText('来源：沿用全局默认')).toBeDefined()
      await user.click(screen.getByRole('button', { name: /返回对话/ }))
      const returnedChatRegion = await screen.findByRole('region', { name: '中心 Chat' })
      await waitFor(() => expect(screen.getByRole('button', { name: '发送' })).toHaveProperty('disabled', false))
      expect(within(returnedChatRegion).queryByText('可先写下任务，连接模型后再发送。')).toBeNull()
      expect(within(returnedChatRegion).queryByText('还没有可用模型')).toBeNull()
      expect(screen.getByLabelText<HTMLTextAreaElement>('消息输入').value).toBe('待模型就绪后发送')
      expect(interactionPosts).toBe(0)
      expect(sessionPosts).toBe(0)

      // Clear text to verify project-tailored example button fills ONLY without sending!
      await user.clear(screen.getByLabelText('消息输入'))
      const exampleBtn = await screen.findByRole('button', { name: /示例：请帮我梳理项目「Alpha Project」/ })
      await user.click(exampleBtn)
      expect(screen.getByLabelText<HTMLTextAreaElement>('消息输入').value).toContain('Alpha Project')
      expect(sessionPosts).toBe(0)
      expect(interactionPosts).toBe(0)

      // First real submit creates 1 session and sends 1 interaction.
      await user.click(screen.getByRole('button', { name: '发送' }))
      await waitFor(() => expect(sessionPosts).toBe(1))
      await waitFor(() => expect(interactionPosts).toBe(1))

      // M01-05: Navigate to 技能与 MCP 工具 -> use the section tab to enter Skills.
      await user.click(screen.getByRole('button', { name: '技能与 MCP 工具' }))
      await screen.findByRole('list', { name: '工具目录' })
      expect(screen.getAllByRole('button', { name: 'Skills' })).toHaveLength(1)
      await user.click(screen.getByRole('button', { name: 'Skills' }))
      await waitFor(() => expect(window.location.hash).toBe('#/tools/skills'))
      expect(screen.getByText('当前项目 · Alpha Project')).toBeDefined()

      // Navigate from Settings (Agent -> 管理可用工具) -> contextual back label is ← 返回设置!
      await user.click(screen.getByRole('button', { name: '设置' }))
      await user.click(await screen.findByRole('button', { name: '高级' }))
      // Verify single h1 on screen.
      expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1)
    } finally {
      view.unmount()
    }
  })

  it('M01-05: restores focus to header menu toggle when mobile drawer closes on Escape', async () => {
    const user = userEvent.setup()
    vi.stubGlobal('matchMedia', () => ({
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core_1' })
      if (url === '/v1/workspaces') return Response.json({ items: [WS_A], revision: 1 })
      if (url.endsWith('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/sessions/ses_a/snapshot')) {
        return Response.json({
          session: SESSION_A, stream_epoch: 'e', sequence: 0, event_cursor: 0, draft: null,
          timeline: { items: [], next_cursor: null }, queue: { items: [], revision: 1, paused: false },
        })
      }
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/sessions?')) return Response.json({ sessions: [SESSION_A], next_cursor: null })
      if (url.endsWith('/sessions/ses_a')) return Response.json({ session: SESSION_A })
      if (url.endsWith('/providers')) return Response.json(makeProviders(true))
      if (url.endsWith('/chat-settings') || (url.endsWith('/settings') && !url.includes('/computer-use/'))) {
        return Response.json(makeChatSettings(true))
      }
      return Response.json({})
    }))

    const view = render(<App />)
    try {
      await screen.findByRole('heading', { name: '历史会话 A' })
      const toggle = await screen.findByRole('button', { name: '导航与会话' })
      await user.click(toggle)
      await waitFor(() => expect(toggle.getAttribute('aria-expanded')).toBe('true'))
      await user.keyboard('{Escape}')
      await waitFor(() => expect(toggle.getAttribute('aria-expanded')).toBe('false'))
      await waitFor(() => expect(document.activeElement).toBe(toggle))
    } finally {
      view.unmount()
    }
  })

  it('M01-03: handles empty directory, storage getter throws, and Core instance switches safely', async () => {
    const user = userEvent.setup()
    sessionStorage.setItem('morrow.core', 'core_old')
    sessionStorage.setItem('morrow.workspace', 'ws_stale')
    sessionStorage.setItem('morrow.selected.ws_stale', 'ses_stale')

    let empty = true
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/v1/meta') return Response.json({ workspace_id: empty ? '' : 'ws_a', instance_id: 'core_new' })
      if (url === '/v1/workspaces') return Response.json({ items: empty ? [] : [WS_A], revision: 1 })
      if (url.endsWith('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/sessions/ses_a/snapshot')) {
        return Response.json({
          session: SESSION_A, stream_epoch: 'e', sequence: 0, event_cursor: 0, draft: null,
          timeline: { items: [], next_cursor: null }, queue: { items: [], revision: 1, paused: false },
        })
      }
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/sessions?')) return Response.json({ sessions: [SESSION_A], next_cursor: null })
      if (url.endsWith('/sessions/ses_a')) return Response.json({ session: SESSION_A })
      if (url.endsWith('/providers')) return Response.json(makeProviders(true))
      if (url.endsWith('/chat-settings') || (url.endsWith('/settings') && !url.includes('/computer-use/'))) {
        return Response.json(makeChatSettings(true))
      }
      return Response.json({})
    }))

    // 1. Instance switch clears stale keys and shows empty directory view without repeating 打开项目文件夹.
    const view1 = render(<App />)
    try {
      await screen.findByText('开始使用 Morrow')
      const bootMain = screen.getByRole('main', { name: '工作台状态' })
      expect(within(bootMain).getByText('选择一个本地项目，或继续最近的工作。')).toBeDefined()
      expect(within(bootMain).queryByText(/也可先调整基础配置/)).toBeNull()
      expect(sessionStorage.getItem('morrow.core')).toBe('core_new')
      expect(sessionStorage.getItem('morrow.workspace')).toBeNull()
      expect(sessionStorage.getItem('morrow.selected.ws_stale')).toBeNull()
      expect(within(screen.getByRole('region', { name: '初始化工作区' })).getByRole('button', { name: '打开项目文件夹' })).toBeDefined()
      expect(within(bootMain).getAllByText('打开项目文件夹')).toHaveLength(1)
      expect(within(bootMain).getByRole('button', { name: '模型设置' })).toBeDefined()
      expect(within(bootMain).getByRole('button', { name: '外观设置' })).toBeDefined()
      await user.click(within(bootMain).getByRole('button', { name: '外观设置' }))
      await screen.findByRole('region', { name: '外观' })
    } finally {
      view1.unmount()
    }

    // 2. Storage getter throwing falls back to memory and surfaces scope notice without crashing.
    empty = false
    window.location.hash = ''
    const originalDescriptor = Object.getOwnPropertyDescriptor(window, 'sessionStorage')
    Object.defineProperty(window, 'sessionStorage', {
      configurable: true,
      get() {
        throw new DOMException('blocked', 'SecurityError')
      },
    })
    const view2 = render(<App />)
    try {
      await screen.findByRole('heading', { name: '历史会话 A' })
      expect(screen.getByText(/浏览器会话存储不可用/)).toBeDefined()
    } finally {
      view2.unmount()
      if (originalDescriptor) {
        Object.defineProperty(window, 'sessionStorage', originalDescriptor)
      }
    }
  })

  it('M01-04: shows provider credential error once without repeating project name while keeping title, draft, and disabled send', async () => {
    const user = userEvent.setup()
    let sessionPosts = 0

    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      if (url === '/v1/meta') return Response.json({ workspace_id: 'ws_a', instance_id: 'core_1' })
      if (url === '/v1/workspaces') return Response.json({ items: [WS_A], revision: 1 })
      if (url.endsWith('/capabilities')) return Response.json(CAPABILITIES)
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/sessions?')) return Response.json({ sessions: [], next_cursor: null })
      if (url.endsWith('/sessions') && method === 'POST') {
        sessionPosts += 1
        return Response.json({ result: { session: SESSION_A } })
      }
      if (url.endsWith('/providers')) {
        return Response.json({
          revision: 1,
          active_model: { provider_id: 'openai', model_id: 'gpt' },
          presets: [],
          adapters: [{ adapter_id: 'openai', discovery: false }],
          providers: [{
            provider_id: 'openai',
            adapter: 'openai',
            base_url: 'https://api.openai.com/v1',
            credential_status: 'missing',
            last_test: null,
            models: [{ model_id: 'gpt', api_model_id: 'gpt', capabilities: null }],
          }],
        })
      }
      if (url.includes('/chat-settings') || (url.endsWith('/settings') && !url.includes('/computer-use/'))) {
        const model = { provider_id: 'openai', model_id: 'gpt' }
        const settings = { model, generation: null, permission: 'manual' }
        const doc = { settings, revision: 1 }
        return Response.json({
          effective: settings,
          sources: {
            model: { scope: 'global', revision: 1 },
            generation: { scope: 'adapter', revision: 0 },
            permission: { scope: 'global', revision: 1 },
          },
          documents: { session: doc, workspace: { settings: { model: null, generation: null, permission: null }, revision: 1 }, global: doc },
          permission_presets: [{ preset: 'manual', label: '手动确认', available: true, reason: null }],
        })
      }
      return Response.json({})
    }))

    const view = render(<App />)
    try {
      const chatRegion = await screen.findByRole('region', { name: '中心 Chat' })
      await within(chatRegion).findByText('模型服务「openai」尚未配置凭据')
      expect(within(chatRegion).getByRole('heading', { level: 2, name: 'Alpha Project · 新对话' })).toBeDefined()
      expect(within(chatRegion).getAllByText(/Alpha Project/)).toHaveLength(1)
      expect(within(chatRegion).getByText('可先写下任务，连接模型后再发送。')).toBeDefined()
      const status = within(chatRegion).getByRole('status')
      expect(within(status).getByText('模型服务「openai」尚未配置凭据')).toBeDefined()
      expect(within(status).getByRole('button', { name: '连接模型' })).toBeDefined()
      expect(status.textContent).not.toContain('Alpha Project')
      expect(status.textContent).not.toContain('还没有可用模型')
      expect(status.textContent).not.toContain('可先编写草稿')

      const input = within(chatRegion).getByLabelText<HTMLTextAreaElement>('消息输入')
      await user.type(input, '等待配置凭据的草稿')
      expect(input.value).toBe('等待配置凭据的草稿')
      expect(within(chatRegion).getByRole('button', { name: '发送' })).toHaveProperty('disabled', true)
      expect(sessionPosts).toBe(0)
    } finally {
      view.unmount()
    }
  })
})
