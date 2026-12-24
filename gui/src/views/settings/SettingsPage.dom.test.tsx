// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../../api/client'
import { NavigationStore } from '../../state/navigation'
import { THEME_STORAGE_KEY } from '../../state/theme'
import { WorkspaceModelDefaults } from './WorkspaceModelDefaults'
import { SettingsPage } from './SettingsPage'
import type { ChatSettingsView, ProviderSettingsView } from '../../api/settings'
import type { AgentDefinitionViewWire, AgentPresetCatalogWire } from '../../api/types'

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
}

const providerView: ProviderSettingsView = {
  revision: 3,
  active_model: null,
  presets: [],
  adapters: [{ adapter_id: 'fake', discovery: false }],
  providers: [{
    provider_id: 'demo',
    adapter: 'fake',
    base_url: 'https://example.test',
    credential_status: 'missing',
    last_test: null,
    models: [{ model_id: 'local', api_model_id: 'vendor', capabilities: null }],
  }],
}

const chatSettings: ChatSettingsView = {
  permission_presets: [{ preset: 'manual', label: '手动', available: true, reason: null }],
  documents: {
    session: { revision: 1, settings: { model: { provider_id: 'demo', model_id: 'local' }, generation: null, permission: 'manual' } },
    workspace: { revision: 1, settings: { model: null, generation: null, permission: null } },
    global: { revision: 1, settings: { model: null, generation: null, permission: null } },
  },
  effective: { model: { provider_id: 'demo', model_id: 'local' }, generation: null, permission: 'manual' },
  sources: {
    model: { scope: 'session', revision: 1 },
    generation: { scope: 'adapter', revision: 0 },
    permission: { scope: 'session', revision: 1 },
  },
}

const presets: AgentPresetCatalogWire = {
  presets: [
    { definition_id: 'builtin_general', role: 'general', name: 'General', description: '通用执行', access: 'write', available: true, preference: null, preference_source: 'inherit_session' },
  ],
  revision: 3,
}

const helper: AgentDefinitionViewWire = {
  definition_id: 'helper',
  origin: 'user',
  source_revision: 2,
  source_hash: null,
  revoked: false,
  desired_ahead_of_published: true,
  source: {
    definition_id: 'helper',
    name: 'Helper',
    description: 'Inspect',
    role_prompt: 'Inspect carefully.',
    skill_version_ids: [],
    tool_requirements: [],
    access_mode_ceiling: 'read',
    max_agent_generation_requests: null,
    model_selection: 'invoking_active',
    derived_from_version_id: null,
    derived_from_definition_id: null,
    derived_from_source_hash: null,
  },
  head: { workspace_id: 'ws_1', definition_id: 'helper', version_id: 'adev_1', source_revision: 2, source_hash: 'a'.repeat(64), enabled: true, row_version: 4 },
  published_version: null,
}

function client(options?: { job?: Record<string, unknown> }) {
  const calls: { url: string; method: string; body: unknown }[] = []
  const fetchImpl: typeof fetch = async (input, init) => {
    const url = String(input)
    const method = (init?.method ?? 'GET').toUpperCase()
    const body = init?.body ? JSON.parse(String(init.body)) : null
    calls.push({ url, method, body })
    const path = url.split('?')[0]
    if (path === '/v1/workspaces') {
      return json({ items: [{ workspace_id: 'ws_1', display_name: 'Demo 工程', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
    }
    if (url.includes('/providers') && !url.includes('/catalog/providers')) return json(providerView)
    if (url.includes('/settings') || url.endsWith('/chat-settings')) return json(chatSettings)
    if (url.includes('/agent-presets')) return json(presets)
    if (url.includes('/catalog/agent-definitions')) return json({ agent_definitions: [helper] })
    if (url.includes('/catalog/providers')) return json({ providers: [], active_model: null })
    if (url.includes('/catalog/skills')) return json({ skills: [] })
    if (url.includes('/catalog/tools')) return json({ tools: [{ name: 'read', description: 'read' }] })
    if (url.includes('/catalog/artifact-contracts')) return json({ contracts: [] })
    if (url.includes('/agent-definitions/') && url.includes('/publish')) {
      return json({ result: { agent_definition: { ...helper, desired_ahead_of_published: false } } })
    }
    if (url.includes('/agent-definitions/quick-save')) {
      return json({ definition_id: 'helper_custom', available_version_id: 'adev_2', enabled: true, agent_definition: helper })
    }
    if (url.includes('/state/status')) {
      return json({ scope: 'data_root', maintaining: false, blockers: ['ws_busy'], backups: ['backup-1'], next_cursor: null })
    }
    if (url.includes('/state-actions')) return json({ command_id: 'cmd_state_1' })
    if (url.includes('/state-jobs/')) {
      return json(options?.job ?? { status: 'succeeded', action: 'doctor', message: '存储健康', result: { checks: 3 } })
    }
    if (url.includes('/state/events')) {
      return json({ events: [{ action: 'backup', message: '已完成' }], next_cursor: null })
    }
    return json({})
  }
  return { client: new ApiClient({ baseUrl: '', token: '', fetchImpl, workspaceId: 'ws_1' }), calls }
}

describe('SettingsPage four tabs', () => {
  let container: HTMLDivElement
  let root: Root

  const localMemory = new Map<string, string>()
  const sessionMemory = new Map<string, string>()
  const makeStorage = (memory: Map<string, string>) => ({
    get length() { return memory.size },
    key(index: number) { return [...memory.keys()][index] ?? null },
    clear() { memory.clear() },
    getItem(key: string) { return memory.get(key) ?? null },
    setItem(key: string, value: string) { memory.set(key, value) },
    removeItem(key: string) { memory.delete(key) },
  })
  const storage = makeStorage(localMemory)
  const session = makeStorage(sessionMemory)

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
    localMemory.clear()
    sessionMemory.clear()
    vi.stubGlobal('localStorage', storage)
    vi.stubGlobal('sessionStorage', session)
    document.documentElement.removeAttribute('data-theme')
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it.each(['effort', 'sandbox', 'valid'])('reports workspace readiness for %s', async issue => {
    const { client: api } = client()
    const catalog = structuredClone(providerView)
    catalog.providers[0].credential_status = 'unchecked'
    const view = structuredClone(chatSettings)
    view.effective.generation = issue === 'effort' ? { reasoning_effort: 'high' } : null
    if (issue === 'sandbox') {
      view.effective.permission = 'auto-sandboxed'
      view.permission_presets.push({ preset: 'auto-sandboxed', label: '沙箱', available: false, reason: '沙箱不可用' })
    }
    view.documents.global.settings = view.effective
    view.documents.session.settings = view.documents.workspace.settings
    catalog.active_model = view.effective.model
    vi.spyOn(api, 'providerSettings').mockResolvedValue(catalog)
    vi.spyOn(api, 'chatSettings').mockResolvedValue(view)
    const status = vi.fn()
    await act(async () => {
      root.render(<WorkspaceModelDefaults client={api} workspaceId="ws_1" workspaceName="Demo"
        catalog={catalog} onStatusChange={status} />)
    })
    expect(status).toHaveBeenLastCalledWith(expect.objectContaining({
      loaded: true, ready: issue === 'valid',
      reason: issue === 'valid' ? '已就绪' : issue === 'sandbox' ? '沙箱不可用' : '当前模型不支持已选思考参数',
    }))
  })

  it('renders four tabs, returns to chat, and keeps providers/appearance without a workspace', async () => {
    const user = userEvent.setup()
    const onNavigate = vi.fn()
    const onBack = vi.fn()
    const { client: api } = client()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" onNavigate={onNavigate} onBack={onBack}
          theme="system" onThemeChange={() => {}} />,
      )
    })
    expect(screen.getByRole('main', { name: '设置' })).toBeDefined()
    expect(screen.getByRole('region', { name: '模型设置' })).toBeDefined()
    expect(screen.getByRole('button', { name: 'Provider 与模型' }).getAttribute('aria-current')).toBe('page')
    await user.click(screen.getByRole('button', { name: '外观' }))
    expect(onNavigate).toHaveBeenCalledWith('appearance')
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="appearance" onNavigate={onNavigate} onBack={onBack}
          theme="system" onThemeChange={() => {}} />,
      )
    })
    expect(screen.getByRole('region', { name: '外观' })).toBeDefined()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="agents" onNavigate={onNavigate} onBack={onBack}
          theme="system" onThemeChange={() => {}} />,
      )
    })
    expect(screen.getByText(/请先打开一个工作区/)).toBeDefined()
    await user.click(screen.getByRole('button', { name: /返回对话/ }))
    expect(onBack).toHaveBeenCalled()
  })

  it('previews and persists theme changes, falling back when storage is invalid', async () => {
    const user = userEvent.setup()
    storage.setItem(THEME_STORAGE_KEY, 'not-a-theme')
    let theme: 'light' | 'dark' | 'system' = 'system'
    const onThemeChange = vi.fn((next: typeof theme) => { theme = next })
    const { client: api } = client()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="appearance" onNavigate={() => {}} onBack={() => {}}
          theme={theme} onThemeChange={value => {
            onThemeChange(value)
            document.documentElement.dataset.theme = value === 'system' ? undefined as unknown as string : value
            if (value === 'system') delete document.documentElement.dataset.theme
            else document.documentElement.dataset.theme = value
            storage.setItem(THEME_STORAGE_KEY, value)
          }} />,
      )
    })
    await user.click(screen.getByRole('button', { name: '深色' }))
    expect(onThemeChange).toHaveBeenCalledWith('dark')
    expect(localMemory.get(THEME_STORAGE_KEY)).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })

  it('shows agent project scope and browsing does not write', async () => {
    const { client: api, calls } = client()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="agents" workspaceId="ws_1" connection="live"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getAllByText(/应用于项目 Demo 工程/).length > 0)
    expect(screen.getByText('通用助手')).toBeDefined()
    expect(screen.getByText(/builtin_general/)).toBeDefined()
    expect(screen.queryByText(/浏览目录不产生物化写入/)).toBeNull()
    const mutating = calls.filter(call => call.method !== 'GET')
    expect(mutating).toEqual([])
  })

  it('copy and publish use the original commands', async () => {
    const user = userEvent.setup()
    const { client: api, calls } = client()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="agents" workspaceId="ws_1" connection="live"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getByRole('button', { name: '复制为自定义' }))
    await user.click(screen.getByRole('button', { name: '复制为自定义' }))
    const name = screen.getByLabelText('自定义 Agent 名称') as HTMLInputElement
    expect(name.value).toBe('通用助手 自定义')
    await user.click(screen.getByRole('button', { name: '保存并启用' }))
    await waitFor(() => calls.some(call => call.url.includes('/quick-save') && call.method === 'POST'))
    await waitFor(() => screen.getByRole('button', { name: '发布版本' }))
    await user.click(screen.getByRole('button', { name: '发布版本' }))
    await waitFor(() => calls.some(call => call.url.includes('/publish') && call.method === 'POST'))
  })

  it('shows diagnostics health, in-place confirm, and advanced details without a JSON dump', async () => {
    const user = userEvent.setup()
    const { client: api } = client()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="diagnostics" connection="live"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getByText('未在维护'))
    expect(screen.getAllByText(/整个数据根/).length).toBeGreaterThan(0)
    expect(screen.getByText(/ws_busy/)).toBeDefined()
    await user.click(screen.getByRole('button', { name: '创建完整备份' }))
    expect(screen.getByRole('dialog', { name: '确认维护操作' })).toBeDefined()
    expect(screen.getAllByText(/不是当前项目或当前会话/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/Crash Report/i)).toBeNull()
    expect(container.querySelector('pre')).toBeNull()
    await user.click(screen.getByText('高级诊断'))
    await user.click(screen.getByRole('button', { name: '读取事件' }))
    await waitFor(() => screen.getByText('backup · 已完成'))
    expect(container.querySelector('pre')).toBeNull()
  })

  it('intercepts leaving an unsaved provider form and leaves after discard', async () => {
    const user = userEvent.setup()
    const { client: api } = client()
    const navigation = new NavigationStore('#/settings/providers')
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          registerGuard={navigation.registerDirtyGuard}
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getByLabelText('demo 凭据'))
    await user.type(screen.getByLabelText('demo 凭据'), 'sk-test')
    const blocked = navigation.navigate({ kind: 'chat' })
    await waitFor(() => screen.getByRole('heading', { name: 'Provider 表单有未保存内容' }))
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '留在此页' }))
    await user.click(screen.getByRole('button', { name: '留在此页' }))
    expect(await blocked).toBe(false)
    expect(navigation.getState().location).toEqual({ kind: 'settings', section: 'providers' })
    const leaving = navigation.navigate({ kind: 'chat' })
    await waitFor(() => screen.getByRole('heading', { name: 'Provider 表单有未保存内容' }))
    await user.click(screen.getByRole('button', { name: '放弃修改' }))
    expect(await leaving).toBe(true)
    expect(navigation.getState().location).toEqual({ kind: 'chat' })
  })

  it('guides when a provider has no credential and does not fake availability', async () => {
    const { client: api } = client()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getByText('待配置凭据'))
    expect(screen.getByRole('button', { name: '测试连接' })).toHaveProperty('disabled', true)
    expect(screen.getByRole('button', { name: '发现模型' })).toHaveProperty('disabled', true)
    expect(screen.queryByText('凭据已配置')).toBeNull()
    expect(screen.queryByText('已配置，未检查')).toBeNull()
  })

  it('changes only the workspace model with no session selected', async () => {
    const user = userEvent.setup()
    const configured: ProviderSettingsView = {
      ...providerView,
      active_model: { provider_id: 'demo', model_id: 'local' },
      providers: [{
        ...providerView.providers[0]!,
        credential_status: 'unchecked',
        models: [{
          model_id: 'local',
          api_model_id: 'vendor',
          capabilities: null,
          effective_capabilities: { reasoning_efforts: ['low'], input_types: ['text'], tool_protocol: 'none' },
        }],
      }],
    }
    const calls: { url: string; method: string; body: unknown }[] = []
    const fetchImpl: typeof fetch = async (input, init) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      const body = init?.body ? JSON.parse(String(init.body)) : null
      calls.push({ url, method, body })
      if (url.split('?')[0] === '/v1/workspaces') {
        return json({ items: [{ workspace_id: 'ws_1', display_name: 'Demo 工程', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
      }
      if (url.includes('/providers') && !url.includes('/catalog/providers')) return json(configured)
      if (url.endsWith('/chat-settings')) return json({
        ...chatSettings,
        documents: {...chatSettings.documents, workspace: {revision: 1, settings: {model: null, generation: null, permission: 'auto-safe'}}},
      })
      return json({})
    }
    const api = new ApiClient({ baseUrl: '', token: '', fetchImpl, workspaceId: 'ws_1' })
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    const projectDefaults = await screen.findByRole('region', { name: '当前项目默认设置' })
    await within(projectDefaults).findByText('demo / local')
    expect(within(projectDefaults).getByText('来源：沿用全局默认')).toBeDefined()
    await user.click(screen.getByRole('button', { name: '更换项目默认模型' }))
    const modelRegion = await screen.findByRole('region', { name: '项目默认模型' })
    await user.click(within(modelRegion).getByRole('button', { name: /^local/ }))
    await waitFor(() => expect(calls.filter(call => call.method === 'POST')).toEqual([{
      url: '/v1/workspaces/ws_1/chat-settings', method: 'POST', body: {
        expected_revision: 1, scope: 'workspace',
        settings: {model: {provider_id: 'demo', model_id: 'local'}, generation: null, permission: 'auto-safe'},
      },
    }]))
  })

  it.each(['compatible', 'incompatible', 'inherit', 'inherited_effort', 'legacy_incompatible'])('resolves project reasoning effort when switching model: %s', async choice => {
    const user = userEvent.setup()
    const spec = (model_id: string, reasoning_efforts: string[]) => ({
      model_id, api_model_id: model_id, capabilities: null,
      effective_capabilities: {reasoning_efforts, input_types: ['text'], tool_protocol: 'none'},
    })
    const catalog: ProviderSettingsView = {...providerView, providers: [{
      ...providerView.providers[0], credential_status: 'unchecked',
      models: [spec('original', ['high']), spec('compatible', ['high']), spec('incompatible', [])],
    }]}
    const inherited = choice === 'inherited_effort' || choice === 'legacy_incompatible'
    const before = {model: {provider_id:'demo', model_id: choice === 'legacy_incompatible' ? 'incompatible' : 'original'},
      generation: inherited ? null : {reasoning_effort:'high'}, permission:'auto-safe'}
    const global = {revision: 4, settings:{...before, model: inherited ? {provider_id:'demo', model_id:'original'} : null,
      generation: inherited ? {reasoning_effort:'high'} : null}}
    const writes: {settings: unknown}[] = []
    const api = new ApiClient({baseUrl:'',token:'',fetchImpl: async (input, init) => {
      const path = String(input)
      if (path.endsWith('/providers')) return json(catalog)
      if (path.endsWith('/chat-settings')) {
        const body = init?.body ? JSON.parse(String(init.body)) : null
        if (body) writes.push(body)
        return json({...chatSettings, documents: {...chatSettings.documents, global, workspace:{revision:5, settings:body?.settings ?? before}}})
      }
      return json({items:[]})
    }})
    await act(async () => root.render(<SettingsPage client={api} section="providers" workspaceId="ws_1"
      onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />))
    await screen.findByRole('button', { name: '更换项目默认模型' })
    await user.click(screen.getByRole('button', { name: '更换项目默认模型' }))
    const modelRegion = await screen.findByRole('region', { name: '项目默认模型' })
    const next = choice === 'inherit' ? null : {provider_id:'demo', model_id: inherited ? 'incompatible' : choice}
    if (choice === 'legacy_incompatible') {
      const inheritChip = screen.getByRole('button', { name: /沿用全局思考设置.*当前模型不支持/ })
      expect(inheritChip).toHaveProperty('disabled', true)
      await user.click(screen.getByRole('button', { name: /接口默认/ }))
    } else if (next === null) {
      await user.click(screen.getByRole('button', { name: '恢复继承' }))
    } else {
      await user.click(within(modelRegion).getByRole('button', { name: new RegExp(`^${next.model_id}`) }))
    }
    if (choice !== 'compatible' && choice !== 'legacy_incompatible') {
      expect(writes).toHaveLength(0)
      await user.click(screen.getByRole('button', {name:'清除项目思考参数并更换'}))
    }
    await waitFor(() => expect(writes).toEqual([{
      expected_revision: 5, scope: 'workspace', settings: {...before, model:next,
        generation: choice === 'compatible' ? before.generation : choice === 'inherit' ? null : {},
      },
    }]))
  })

  it('reloads agent presets for the next workspace without flashing the previous catalog', async () => {
    let releaseSecond: ((value: Response) => void) | undefined
    const secondPending = new Promise<Response>(resolve => { releaseSecond = resolve })
    const firstPresets = presets
    const secondPresets: AgentPresetCatalogWire = {
      presets: [
        { definition_id: 'builtin_explore', role: 'explore', name: 'Explore Two', description: '第二项目探查', access: 'read', available: true, preference: null, preference_source: 'inherit_session' },
      ],
      revision: 4,
    }
    const calls: { url: string; method: string }[] = []
    const fetchFor = (workspaceId: string, presetsResponse: Promise<Response> | Response): typeof fetch => async (input, init) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      calls.push({ url, method })
      const path = url.split('?')[0]
      if (path === '/v1/workspaces') {
        return json({ items: [
          { workspace_id: 'ws_1', display_name: 'Demo 工程', path: '/tmp', available: true, last_used_at: null, git_root: null },
          { workspace_id: 'ws_2', display_name: '第二工程', path: '/tmp2', available: true, last_used_at: null, git_root: null },
        ], revision: 1 })
      }
      if (url.includes('/agent-presets')) {
        expect(url).toContain(`/v1/workspaces/${workspaceId}/agent-presets`)
        return presetsResponse
      }
      if (url.includes('/catalog/agent-definitions')) return json({ agent_definitions: [] })
      if (url.includes('/catalog/providers')) return json({ providers: [], active_model: null })
      if (url.includes('/catalog/skills')) return json({ skills: [] })
      if (url.includes('/catalog/tools')) return json({ tools: [{ name: 'read', description: 'read' }] })
      if (url.includes('/catalog/artifact-contracts')) return json({ contracts: [] })
      return json({})
    }
    const first = new ApiClient({ baseUrl: '', token: '', fetchImpl: fetchFor('ws_1', json(firstPresets)), workspaceId: 'ws_1' })
    await act(async () => {
      root.render(
        <SettingsPage client={first} section="agents" workspaceId="ws_1" connection="live"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getByText('通用助手'))
    expect(screen.getAllByText(/应用于项目 Demo 工程/).length).toBeGreaterThan(0)

    const second = new ApiClient({ baseUrl: '', token: '', fetchImpl: fetchFor('ws_2', secondPending), workspaceId: 'ws_2' })
    await act(async () => {
      root.render(
        <SettingsPage client={second} section="agents" workspaceId="ws_2" connection="live"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    expect(screen.queryByText('通用助手')).toBeNull()
    expect(screen.getByText('正在读取 Agent 目录…')).toBeDefined()
    expect(screen.getAllByText(/应用于项目 (第二工程|ws_2)/).length).toBeGreaterThan(0)
    await act(async () => {
      releaseSecond?.(json(secondPresets))
    })
    await waitFor(() => screen.getByText('项目探索'))
    expect(screen.queryByText('通用助手')).toBeNull()
    expect(calls.filter(call => call.url.includes('/agent-presets')).every(call => call.method === 'GET')).toBe(true)
  })

  it('keeps credential input out of web storage, console, and the allowlisted key set', async () => {
    const user = userEvent.setup()
    const secret = 'sk-test-credential-never-store'
    const leaked: string[] = []
    const tap = (level: string) => (...args: unknown[]) => {
      leaked.push(`${level}:${args.map(value => typeof value === 'string' ? value : JSON.stringify(value)).join(' ')}`)
    }
    vi.spyOn(console, 'log').mockImplementation(tap('log'))
    vi.spyOn(console, 'info').mockImplementation(tap('info'))
    vi.spyOn(console, 'debug').mockImplementation(tap('debug'))
    vi.spyOn(console, 'warn').mockImplementation(tap('warn'))
    vi.spyOn(console, 'error').mockImplementation(tap('error'))
    const { client: api } = client()
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getByLabelText('demo 凭据'))
    await user.type(screen.getByLabelText('demo 凭据'), secret)
    const stored = [...localMemory.entries(), ...sessionMemory.entries()]
    expect(stored.map(([key]) => key).every(key => (
      key === THEME_STORAGE_KEY
      || key === 'morrow.sidebar.collapsed.v1'
      || key === 'morrow.chatDrafts.v1'
      || key === 'morrow.chatOutbox.v1'
      || key === 'morrow.attachments.v1'
      || key === 'morrow.workspace'
      || key.startsWith('morrow.selected.')
      || key.startsWith('morrow.inspector.v1.')
      || key.startsWith('morrow.editor.draft.')
    ) || stored.length === 0)).toBe(true)
    expect(stored.some(([, value]) => value.includes(secret))).toBe(false)
    expect(leaked.some(line => line.includes(secret))).toBe(false)
    expect((screen.getByLabelText('demo 凭据') as HTMLInputElement).type).toBe('password')
  })

  it('R4: unifies project default permission options with inherit-global effective label, risk note, and save error recovery', async () => {
    const user = userEvent.setup()
    let failSave = false
    let workspacePermission: 'manual' | 'auto-safe' | 'auto-sandboxed' | 'full-access-manual' | null = null
    let revision = 1
    const allPresets: ChatSettingsView['permission_presets'] = [
      { preset: 'manual', label: '项目写入与主机命令直接执行，部分操作需审批', available: true, reason: null },
      { preset: 'auto-safe', label: '项目写入与主机命令直接执行，自动批准安全操作', available: true, reason: null },
      { preset: 'auto-sandboxed', label: '原生沙箱自动执行', available: false, reason: '原生沙箱不可用' },
      { preset: 'full-access-manual', label: '完整访问，手动审批', available: true, reason: null },
    ]
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        if (url.split('?')[0] === '/v1/workspaces') {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'Demo 工程', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.endsWith('/providers')) return json(providerView)
        if (url.endsWith('/chat-settings')) {
          if (init?.method === 'POST') {
            if (failSave) {
              failSave = false
              return json({ error: { message: '项目权限写入冲突' } }, 409)
            }
            const body = JSON.parse(String(init.body)) as { settings: { permission: typeof workspacePermission } }
            workspacePermission = body.settings.permission
            revision += 1
          }
          return json({
            permission_presets: allPresets,
            documents: {
              session: { revision: 1, settings: { model: null, generation: null, permission: null } },
              workspace: { revision, settings: { model: null, generation: null, permission: workspacePermission } },
              global: { revision: 1, settings: { model: null, generation: null, permission: 'manual' } },
            },
            effective: { model: null, generation: null, permission: workspacePermission ?? 'manual' },
            sources: {
              model: { scope: 'adapter', revision: 0 },
              generation: { scope: 'adapter', revision: 0 },
              permission: { scope: workspacePermission ? 'workspace' : 'global', revision },
            },
          })
        }
        return json({})
      },
    })

    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })

    await screen.findByText('沿用全局 · 本机执行 · 无系统隔离')
    await user.click(screen.getByRole('button', { name: '更换项目默认权限' }))
    const group = await screen.findByRole('group', { name: '项目默认权限' })
    expect(within(group).getByRole('button', { name: /继承全局 · 本机执行/ }).getAttribute('aria-pressed')).toBe('true')
    expect(within(group).getByText('本机命令可访问项目外资源。')).toBeDefined()
    expect(within(group).getByRole('button', { name: /沙箱执行/ })).toHaveProperty('disabled', true)
    expect(within(group).getByText('原生沙箱不可用')).toBeDefined()

    // Save fails -> displays error and effective permission remains unchanged.
    failSave = true
    await user.click(within(group).getByRole('button', { name: /本机执行 · 自动批准安全项/ }))
    await waitFor(() => expect(within(group).getByRole('alert').textContent).toContain('项目权限写入冲突'))
    expect(within(group).getByText(/当前生效权限仍为：本机执行/)).toBeDefined()
    expect(within(group).getByRole('button', { name: /继承全局 · 本机执行/ }).getAttribute('aria-pressed')).toBe('true')

    // Save succeeds -> updates current mark to full-access-manual and removes host-local risk note.
    await user.click(within(group).getByRole('button', { name: /完整访问/ }))
    await waitFor(() => expect(within(group).getByRole('button', { name: /完整访问/ }).getAttribute('aria-pressed')).toBe('true'))
    expect(within(group).queryByText('本机命令可访问项目外资源。')).toBeNull()

    // Escape closes inline permission picker and returns focus to the trigger.
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('group', { name: '项目默认权限' })).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '更换项目默认权限' }))
  })

  it('R3: changes project model from inherited alpha to beta, survives refresh, and restores inherit without altering global alpha', async () => {
    const user = userEvent.setup()
    const multiCatalog: ProviderSettingsView = {
      ...providerView,
      active_model: { provider_id: 'demo', model_id: 'alpha' },
      providers: [{
        ...providerView.providers[0]!,
        credential_status: 'unchecked',
        last_test: { ok: true, message: null },
        models: [
          { model_id: 'alpha', api_model_id: 'alpha', capabilities: null },
          { model_id: 'beta', api_model_id: 'beta', capabilities: null },
        ],
      }],
    }
    let workspaceModel: { provider_id: string; model_id: string } | null = null
    let workspaceRevision = 1
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        if (url.split('?')[0] === '/v1/workspaces') {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'project', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.endsWith('/providers')) return json(multiCatalog)
        if (url.endsWith('/chat-settings')) {
          if (init?.method === 'POST') {
            const body = JSON.parse(String(init.body)) as { scope: string; settings: { model: typeof workspaceModel } }
            expect(body.scope).toBe('workspace')
            workspaceModel = body.settings.model
            workspaceRevision += 1
          }
          return json({
            permission_presets: [{ preset: 'manual', label: '手动', available: true, reason: null }],
            documents: {
              session: { revision: 1, settings: { model: null, generation: null, permission: null } },
              workspace: { revision: workspaceRevision, settings: { model: workspaceModel, generation: null, permission: null } },
              global: { revision: 1, settings: { model: { provider_id: 'demo', model_id: 'alpha' }, generation: null, permission: 'manual' } },
            },
            effective: { model: workspaceModel ?? { provider_id: 'demo', model_id: 'alpha' }, generation: null, permission: 'manual' },
            sources: {
              model: { scope: workspaceModel ? 'workspace' : 'global', revision: workspaceRevision },
              generation: { scope: 'adapter', revision: 0 },
              permission: { scope: 'global', revision: 1 },
            },
          })
        }
        return json({})
      },
    })

    const renderPage = () => act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })

    await renderPage()
    const projectCard1 = await screen.findByRole('region', { name: '当前项目默认设置' })
    await within(projectCard1).findByText('demo / alpha')
    expect(within(projectCard1).getByText('来源：沿用全局默认')).toBeDefined()
    await user.click(screen.getByRole('button', { name: '更换项目默认模型' }))
    const region = await screen.findByRole('region', { name: '项目默认模型' })
    await user.click(within(region).getByRole('button', { name: /^beta/ }))
    await within(projectCard1).findByText('demo / beta')
    expect(screen.getByText(/已保存到 project/)).toBeDefined()
    expect(within(screen.getByRole('region', { name: '全局默认设置' })).getByText('demo / alpha')).toBeDefined()

    // Remount to simulate refresh -> project still resolves to beta, global remains alpha.
    act(() => root.unmount())
    root = createRoot(container)
    await renderPage()
    const projectCard2 = await screen.findByRole('region', { name: '当前项目默认设置' })
    await within(projectCard2).findByText('demo / beta')
    expect(within(projectCard2).getByText('来源：本项目指定（project，不会改动全局默认）')).toBeDefined()
    expect(within(screen.getByRole('region', { name: '全局默认设置' })).getByText('demo / alpha')).toBeDefined()

    // Restore inherit -> reverts project back to global alpha.
    await user.click(screen.getByRole('button', { name: '更换项目默认模型' }))
    await user.click(await screen.findByRole('button', { name: '恢复继承' }))
    await within(projectCard2).findByText('demo / alpha')
    expect(within(projectCard2).getAllByText('来源：沿用全局默认').length).toBeGreaterThan(0)
  })

  it('01.2 & 08.1: hides empty adapter select with retry, separates common vs advanced first screen, and distinguishes unconfigured global', async () => {
    const user = userEvent.setup()
    let failAdapters = true
    const noAdapterCatalog: ProviderSettingsView = {
      revision: 1,
      active_model: null,
      presets: [],
      adapters: [],
      providers: [],
    }
    const readyCatalog: ProviderSettingsView = {
      revision: 2,
      active_model: null,
      presets: [],
      adapters: [{ adapter_id: 'openai', discovery: true }],
      providers: [{
        provider_id: 'local',
        adapter: 'openai',
        base_url: 'http://127.0.0.1:11434/v1',
        credential_status: 'unchecked',
        last_test: { ok: true, message: null },
        models: [{ model_id: 'alpha', api_model_id: 'alpha-v1', capabilities: null }],
      }],
    }
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.split('?')[0] === '/v1/workspaces') {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'project', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.endsWith('/providers')) return json(failAdapters ? noAdapterCatalog : readyCatalog)
        if (url.endsWith('/chat-settings')) {
          return json({
            ...chatSettings,
            documents: {
              ...chatSettings.documents,
              workspace: { revision: 1, settings: { model: null, generation: null, permission: null } },
              global: { revision: 1, settings: { model: null, generation: null, permission: 'manual' } },
            },
            effective: { model: null, generation: null, permission: 'manual' },
          })
        }
        return json({})
      },
    })

    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })

    // Empty adapters must never render an empty <select> or dead project defaults form; shows reason + retry.
    await screen.findByText('未检测到可用接口，暂时无法连接模型。')
    expect(screen.queryByRole('combobox', { name: '接口类型' })).toBeNull()
    expect(screen.queryByRole('region', { name: '当前项目默认设置' })).toBeNull()
    expect(screen.queryByRole('button', { name: '选择项目模型' })).toBeNull()
    expect(screen.getByRole('button', { name: '更改外观' })).toBeDefined()
    failAdapters = false
    await user.click(screen.getByRole('button', { name: '重新检测' }))
    await screen.findByText('全局未配置默认模型')
    expect(screen.getByText('来源：全局未配置，本项目也未单独指定')).toBeDefined()
    expect(screen.getByRole('button', { name: '更换项目默认模型' }).textContent).toBe('选择项目模型')

    // Common tier puts project model answer first without technical adapter/API mapping details.
    expect(screen.queryByRole('region', { name: '模型就绪状态' })).toBeNull()
    expect(screen.queryByText('alpha → alpha-v1')).toBeNull()
    // Switching to Advanced reveals readiness card and API mapping details at top.
    await user.click(screen.getByRole('button', { name: '高级' }))
    expect(screen.getByRole('region', { name: '模型就绪状态' })).toBeDefined()
    expect(screen.getByText('alpha → alpha-v1')).toBeDefined()
  })

  it('R7: separates common and advanced tiers, preserves unsubmitted form state, and guides connection when unconfigured', async () => {
    const user = userEvent.setup()
    const emptyCatalog: ProviderSettingsView = {
      revision: 1,
      active_model: null,
      presets: [{ preset_id: 'openai', provider_id: 'openai', adapter: 'openai', base_url: 'https://api.openai.com/v1', model_id: 'gpt', api_model_id: 'gpt' }],
      adapters: [{ adapter_id: 'openai', discovery: true }],
      providers: [],
    }
    const configuredCatalog: ProviderSettingsView = {
      revision: 2,
      active_model: { provider_id: 'local', model_id: 'alpha' },
      presets: emptyCatalog.presets,
      adapters: emptyCatalog.adapters,
      providers: [{
        provider_id: 'local',
        adapter: 'openai',
        base_url: 'http://127.0.0.1:11434/v1',
        credential_status: 'unchecked',
        last_test: { ok: true, message: null },
        models: [{ model_id: 'alpha', api_model_id: 'alpha', capabilities: null }],
      }],
    }
    let currentCatalog = emptyCatalog
    const navigation = new NavigationStore('#/settings/providers')
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        if (url.split('?')[0] === '/v1/workspaces') {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'project', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.endsWith('/providers')) return json(currentCatalog)
        if (url.endsWith('/chat-settings')) return json(chatSettings)
        return json({})
      },
    })

    // 1. Unconfigured (no providers): presents 选择服务 directly without readiness or empty project defaults clutter.
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1" registerGuard={navigation.registerDirtyGuard}
          onNavigate={() => {}} onBack={() => {}} onManageWorkflows={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    const guide = await screen.findByRole('region', { name: '连接模型' })
    expect(within(guide).getByRole('heading', { name: '选择服务' })).toBeDefined()
    expect(within(guide).getByRole('button', { name: '添加预设 openai' })).toBeDefined()
    expect(screen.queryByRole('region', { name: '模型就绪状态' })).toBeNull()
    expect(screen.queryByRole('region', { name: '当前项目默认设置' })).toBeNull()
    expect(screen.getByRole('button', { name: '更改外观' })).toBeDefined()

    // 2. Configured healthy provider: common tier hides low-frequency maintenance and advanced links.
    currentCatalog = configuredCatalog
    act(() => root.unmount())
    root = createRoot(container)
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1" registerGuard={navigation.registerDirtyGuard}
          onNavigate={() => {}} onBack={() => {}} onManageWorkflows={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await screen.findByText('最近测试：连接成功')
    expect(screen.getByRole('button', { name: '常用' }).getAttribute('aria-pressed')).toBe('true')
    expect(screen.queryByRole('textbox', { name: 'local 服务地址' })).toBeNull()
    expect(screen.getByLabelText('local 服务地址').closest('form')?.hidden).toBe(true)
    expect(screen.queryByRole('button', { name: '打开工作流模板' })).toBeNull()
    expect(screen.getByRole('button', { name: '更改外观' })).toBeDefined()

    // Switch to 高级 -> reveals maintenance fields & workflow/agent/diagnostics links.
    await user.click(screen.getByRole('button', { name: '高级' }))
    expect(screen.getByRole('button', { name: '高级' }).getAttribute('aria-pressed')).toBe('true')
    const urlInput = screen.getByRole('textbox', { name: 'local 服务地址' }) as HTMLInputElement
    const credInput = screen.getByLabelText('local 凭据') as HTMLInputElement
    expect(screen.getByRole('button', { name: '打开工作流模板' })).toBeDefined()

    // Type unsubmitted edits, switch back to 常用 -> values, dirty banner, and leave guard stay intact.
    await user.clear(urlInput)
    await user.type(urlInput, 'http://127.0.0.1:9999/v1')
    await user.type(credInput, 'sk-draft-keep')
    await user.click(screen.getByRole('button', { name: '常用' }))
    expect(screen.getByText(/切换「常用 \/ 高级」不会清空已填写内容/)).toBeDefined()
    expect((screen.getByLabelText('local 服务地址') as HTMLInputElement).value).toBe('http://127.0.0.1:9999/v1')
    expect((screen.getByLabelText('local 凭据') as HTMLInputElement).value).toBe('sk-draft-keep')

    const navBlocked = navigation.navigate({ kind: 'chat' })
    await waitFor(() => screen.getByRole('heading', { name: 'Provider 表单有未保存内容' }))
    await user.click(screen.getByRole('button', { name: '留在此页' }))
    expect(await navBlocked).toBe(false)
  })

  it('08.1: marks missing global and workspace models as unavailable instead of pretending ready', async () => {
    const staleCatalog: ProviderSettingsView = {
      ...providerView,
      active_model: { provider_id: 'gone', model_id: 'retired-global' },
      providers: [{
        ...providerView.providers[0]!,
        credential_status: 'unchecked',
      }],
    }
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.split('?')[0] === '/v1/workspaces') {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'project', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.endsWith('/providers')) return json(staleCatalog)
        if (url.endsWith('/chat-settings')) {
          return json({
            ...chatSettings,
            documents: {
              ...chatSettings.documents,
              workspace: { revision: 1, settings: { model: { provider_id: 'gone', model_id: 'retired-ws' }, generation: null, permission: null } },
            },
            effective: { model: { provider_id: 'gone', model_id: 'retired-ws' }, generation: null, permission: 'manual' },
          })
        }
        return json({})
      },
    })
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    const defaultsCard = await screen.findByRole('region', { name: '当前项目默认设置' })
    expect(within(defaultsCard).getByText('原模型不可用（gone / retired-ws）')).toBeDefined()
    expect(within(defaultsCard).getByText('原模型已不在可用目录中，请重新选择。')).toBeDefined()
    const globalCard = screen.getByRole('region', { name: '全局默认设置' })
    expect(within(globalCard).getByText('原模型不可用（gone / retired-global）')).toBeDefined()
    expect(within(globalCard).getByText('原模型已不在可用目录中，请重新指定全局默认。')).toBeDefined()
  })

  it('R7: tracks unsaved preset preference edits without saving on change and keeps custom names untranslated', async () => {
    const user = userEvent.setup()
    const navigation = new NavigationStore('#/settings/agents')
    const catalogWithCustom: AgentPresetCatalogWire = {
      presets: [
        { definition_id: 'builtin_general', role: 'general', name: 'General', description: 'General-purpose agent...', access: 'write', available: true, preference: null, preference_source: 'inherit_session' },
        { definition_id: 'builtin_explore', role: 'explore', name: 'Explore', description: 'Read-only investigator...', access: 'read', available: true, preference: null, preference_source: 'inherit_session' },
        { definition_id: 'builtin_review', role: 'review', name: 'Review', description: 'Independent read-only verifier...', access: 'read', available: false, preference: null, preference_source: 'inherit_session' },
      ],
      revision: 3,
    }
    const writes: unknown[] = []
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        const method = (init?.method ?? 'GET').toUpperCase()
        if (method !== 'GET') writes.push({ url, method })
        if (url.split('?')[0] === '/v1/workspaces') {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'project', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.includes('/agent-presets')) return json(catalogWithCustom)
        if (url.includes('/catalog/agent-definitions')) return json({ agent_definitions: [helper] })
        if (url.includes('/catalog/providers')) {
          return json({
            providers: [{ provider_id: 'local', adapter: 'openai', models: [{ model_id: 'beta', active: true }] }],
            active_model: { provider_id: 'local', model_id: 'beta' },
          })
        }
        if (url.includes('/catalog/skills')) return json({ skills: [] })
        if (url.includes('/catalog/tools')) return json({ tools: [{ name: 'read', description: 'read' }] })
        return json({})
      },
    })

    await act(async () => {
      root.render(
        <SettingsPage client={api} section="agents" workspaceId="ws_1" connection="live"
          registerGuard={navigation.registerDirtyGuard}
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })

    await waitFor(() => screen.getByText('通用助手'))
    expect(screen.getByText('项目探索')).toBeDefined()
    expect(screen.getByText('代码审查')).toBeDefined()
    expect(within(screen.getByRole('region', { name: 'Agent 预设与自定义' })).getByText('Helper')).toBeDefined()
    expect(screen.getByText(/builtin_general/)).toBeDefined()
    expect(screen.queryByText(/走原定义命令/)).toBeNull()

    await user.selectOptions(screen.getByLabelText('通用助手 模型偏好'), 'local/beta')
    expect(writes).toHaveLength(0)
    expect(screen.getByText('有未保存修改')).toBeDefined()

    const leaving = navigation.navigate({ kind: 'chat' })
    await waitFor(() => screen.getByRole('heading', { name: 'Agent 编辑尚未保存' }))
    await user.click(screen.getByRole('button', { name: '留在此页' }))
    expect(await leaving).toBe(false)
  })

  it('displays credential store backend and env override without leaking secrets', async () => {
    const view: ProviderSettingsView = {
      ...providerView,
      credential_store: { backend: 'keyring', env_override: true },
      providers: [{ ...providerView.providers[0]!, credential_status: 'unchecked' }],
    }
    const { client: api } = client()
    vi.spyOn(api, 'providerSettings').mockResolvedValue(view)
    await act(async () => {
      root.render(
        <SettingsPage client={api} section="providers" workspaceId="ws_1"
          onNavigate={() => {}} onBack={() => {}} theme="system" onThemeChange={() => {}} />,
      )
    })
    await waitFor(() => screen.getByText('已配置，未检查'))
    expect(screen.getByText('系统凭据库（环境变量覆盖）')).toBeTruthy()
  })
})
