// @vitest-environment jsdom
import { StrictMode, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act, renderHook, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatModelControl, useChatSettings, type ChatSettingsState } from './ChatSettingsBar'
import type { ApiClient } from '../api/client'
import type { ChatSettings, ChatSettingsView, ProviderSettingsView } from '../api/settings'

const catalog: ProviderSettingsView = {
  revision: 1,
  active_model: { provider_id: 'demo', model_id: 'local' },
  adapters: [],
  presets: [],
  providers: [{
    provider_id: 'demo',
    adapter: 'fake',
    base_url: 'https://example.test',
    credential_status: 'unchecked',
    last_test: null,
    models: [{ model_id: 'local', api_model_id: 'vendor', capabilities: null, effective_capabilities: { reasoning_efforts: ['low', 'high'], input_types: ['text'], tool_protocol: 'none' } }],
  }],
}

const value: ChatSettingsView = {
  permission_presets: [{ preset: 'manual', label: '手动', available: true, reason: null }],
  documents: {
    session: { revision: 1, settings: { model: { provider_id: 'demo', model_id: 'local' }, generation: { reasoning_effort: 'low' }, permission: 'manual' } },
    workspace: { revision: 1, settings: { model: null, generation: null, permission: null } },
    global: { revision: 1, settings: { model: { provider_id: 'demo', model_id: 'local' }, generation: null, permission: null } },
  },
  effective: { model: { provider_id: 'demo', model_id: 'local' }, generation: { reasoning_effort: 'low' }, permission: 'manual' },
  sources: {
    model: { scope: 'session', revision: 1 },
    generation: { scope: 'session', revision: 1 },
    permission: { scope: 'session', revision: 1 },
  },
}

function settings(overrides: Partial<ChatSettingsState> = {}): ChatSettingsState {
  return {
    value,
    catalog,
    busy: false,
    error: '',
    ready: true,
    active: false,
    model: value.effective.model,
    efforts: ['low', 'high'],
    effort: 'low',
    permission: 'manual',
    permissionPresets: value.permission_presets,
    reload: vi.fn(async () => null), save: vi.fn(async () => {}),
    ...overrides,
  }
}

describe('ChatModelControl session-only composer', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
  })

  it('keeps session model/thinking and inheritance, and links to settings', async () => {
    const user = userEvent.setup()
    const onOpenSettings = vi.fn()
    const state = settings()
    await act(async () => {
      root.render(<ChatModelControl settings={state} onOpenSettings={onOpenSettings} />)
    })
    await user.click(screen.getByTitle('模型与思考程度'))
    expect(screen.getByRole('region', { name: '会话模型' })).toBeDefined()
    expect(screen.getByRole('region', { name: '思考程度' })).toBeDefined()
    expect(screen.getByText((_, node) => node?.tagName === 'P' && node.textContent === '来源：当前会话单独指定')).toBeDefined()
    expect(screen.getByRole('button', { name: '恢复继承' })).toBeDefined()
    expect(screen.queryByRole('button', { name: '管理 Provider' })).toBeNull()
    expect(screen.queryByRole('button', { name: '设为工作区默认' })).toBeNull()
    expect(screen.queryByRole('button', { name: '设为全局默认' })).toBeNull()
    await user.click(screen.getByRole('button', { name: '打开 Provider 设置' }))
    expect(onOpenSettings).toHaveBeenCalledTimes(1)
  })

  it('does not present missing credentials or unavailable models as selectable', async () => {
    const user = userEvent.setup()
    const save = vi.fn(async () => {})
    const missing = {
      ...catalog,
      providers: [{
        ...catalog.providers[0]!,
        credential_status: 'missing' as const,
        models: [
          catalog.providers[0]!.models[0]!,
          { model_id: 'other', api_model_id: 'other', capabilities: null },
        ],
      }],
    }
    const state = settings({
      catalog: missing,
      ready: false,
      save,
      model: { provider_id: 'gone', model_id: 'retired' },
    })
    await act(async () => {
      root.render(<ChatModelControl settings={state} onOpenSettings={() => {}} />)
    })
    expect(screen.getByLabelText('模型配置不可用')).toBeDefined()
    await user.click(screen.getByTitle('模型与思考程度'))
    const sessionModel = screen.getByRole('region', { name: '会话模型' })
    const buttons = [...sessionModel.querySelectorAll('button')]
    const unavailable = buttons.find(button => button.textContent?.includes('已不可用'))
    expect(unavailable?.disabled).toBe(true)
    expect(unavailable?.textContent).toContain('gone / retired')
    const missingCredential = buttons.find(button => button.textContent?.includes('local'))
    expect(missingCredential?.disabled).toBe(true)
    expect(missingCredential?.textContent).toContain('缺少凭据')
    expect(screen.queryByRole('button', { name: 'local' })).toBeNull()
    expect(save).not.toHaveBeenCalled()
  })

  it('keeps an empty catalog honest and does not invent a usable model', async () => {
    const user = userEvent.setup()
    const state = settings({
      catalog: { ...catalog, providers: [], active_model: null },
      model: null,
      ready: false,
      value: {
        ...value,
        effective: { ...value.effective, model: null },
      },
    })
    await act(async () => {
      root.render(<ChatModelControl settings={state} onOpenSettings={() => {}} />)
    })
    expect(screen.getAllByText('选择模型').length).toBeGreaterThan(0)
    expect(screen.getByLabelText('模型配置不可用')).toBeDefined()
    await user.click(screen.getByTitle('模型与思考程度'))
    const sessionModel = screen.getByRole('region', { name: '会话模型' })
    const enabled = [...sessionModel.querySelectorAll('button')].filter(button => !button.disabled)
    expect(enabled).toEqual([])
  })

  it('saves only session chat settings and notes that a live run stays frozen', async () => {
    const user = userEvent.setup()
    const save = vi.fn(async (_settings: ChatSettings, _scope?: 'session' | 'workspace' | 'global') => {})
    const state = settings({ save, active: true })
    await act(async () => {
      root.render(<ChatModelControl settings={state} onOpenSettings={() => {}} />)
    })
    await user.click(screen.getByTitle('模型与思考程度'))
    expect(screen.getByText(/继续使用原任务设置/)).toBeDefined()
    expect(screen.getByText(/新选择仅用于后续新消息/)).toBeDefined()
    await user.click(screen.getByRole('button', { name: '恢复继承' }))
    expect(save).toHaveBeenCalledTimes(1)
    expect(save).toHaveBeenCalledWith({ model: null, generation: null, permission: 'manual' })
    const payload = save.mock.calls[0][0]
    expect(payload).not.toHaveProperty('run_id')
    expect(payload).not.toHaveProperty('agent_run_id')
    expect(payload).not.toHaveProperty('task_run_id')
    expect(payload).not.toHaveProperty('workflow_run_id')
  })

  it('01.2 & 02.1 & 02.5: never displays stale m1 when no service exists, exposes full model name on title, and hides effort when unsupported', async () => {
    const user = userEvent.setup()
    const emptyServiceState = settings({
      catalog: { ...catalog, providers: [], active_model: null },
      model: { provider_id: 'old', model_id: 'm1' },
      efforts: ['high'],
      effort: 'high',
      ready: false,
    })
    await act(async () => {
      root.render(<ChatModelControl settings={emptyServiceState} onOpenSettings={() => {}} />)
    })
    const trigger = screen.getByTitle('模型与思考程度')
    expect(trigger.textContent).toContain('原模型不可用')
    expect(trigger.textContent).not.toContain('m1')

    // Model without reasoning efforts hides reasoning section while keeping full identity on title.
    const longCatalog: ProviderSettingsView = {
      ...catalog,
      providers: [
        {
          provider_id: 'alpha-cloud',
          adapter: 'openai',
          base_url: 'https://a.test/v1',
          credential_status: 'unchecked',
          last_test: null,
          models: [{ model_id: 'very-long-model-identifier-without-reasoning', api_model_id: 'v1', capabilities: null }],
        },
        {
          provider_id: 'beta-local',
          adapter: 'openai',
          base_url: 'https://b.test/v1',
          credential_status: 'unchecked',
          last_test: null,
          models: [{ model_id: 'very-long-model-identifier-without-reasoning', api_model_id: 'v1', capabilities: null }],
        },
      ],
    }
    const longState = settings({
      catalog: longCatalog,
      model: { provider_id: 'alpha-cloud', model_id: 'very-long-model-identifier-without-reasoning' },
      efforts: [],
      effort: '',
      ready: true,
    })
    await act(async () => {
      root.render(<ChatModelControl settings={longState} onOpenSettings={() => {}} />)
    })
    const nameEl = screen.getByTitle('alpha-cloud / very-long-model-identifier-without-reasoning')
    expect(nameEl).toBeDefined()
    await user.click(screen.getByTitle('模型与思考程度'))
    expect(screen.queryByRole('region', { name: '思考程度' })).toBeNull()

    const badEffort = settings({
      efforts: ['low'],
      effort: 'high',
      ready: false,
    })
    await act(async () => {
      root.render(<ChatModelControl settings={badEffort} onOpenSettings={() => {}} />)
    })
    expect(screen.getByLabelText('模型配置不可用')).toBeDefined()
    expect(screen.getByTitle('模型与思考程度').getAttribute('aria-label')).toContain('思考参数不可用')
  })
})

it('rechecks readiness on focus and external changes when all settings revisions stay the same', async () => {
  const sandbox = (available: boolean): ChatSettingsView => ({
    ...value, effective:{...value.effective, permission:'auto-sandboxed'},
    permission_presets:[{preset:'auto-sandboxed', label:'原生沙箱', available, reason:null}],
  })
  const snapshot = sandbox(true)
  const chatSettings = vi.fn(async () => sandbox(false))
  const providerSettings = vi.fn(async () => catalog)
  const client = {chatSettings, providerSettings} as unknown as ApiClient
  const onPermission = vi.fn()
  const {result, unmount} = renderHook(() => useChatSettings({
    client, workspace:'ws', session:'ses', active:false, snapshot, onPermission,
  }))
  try {
    await waitFor(() => expect(result.current.value).toEqual(sandbox(false)))
    expect(result.current.value?.documents).toEqual(snapshot.documents)
    expect(result.current.ready).toBe(false)
    chatSettings.mockResolvedValue(sandbox(true))
    await act(async () => {window.dispatchEvent(new Event('focus'))})
    expect(result.current.ready).toBe(true)
    providerSettings.mockResolvedValue({...catalog, providers:[]})
    await act(async () => {window.dispatchEvent(new Event('morrow:chat-defaults-changed'))})
    expect(result.current.ready).toBe(false)
  } finally { unmount() }
})

it('shares the initial settings/catalog load with a same-version snapshot in StrictMode', async () => {
  let resolve!: (settings: ChatSettingsView) => void
  const chatSettings = vi.fn(() => new Promise<ChatSettingsView>(done => {resolve = done}))
  const providerSettings = vi.fn(async () => catalog)
  const client = {chatSettings, providerSettings} as unknown as ApiClient
  const onPermission = vi.fn()
  const {result, rerender, unmount} = renderHook(({snapshot}: {snapshot?: ChatSettingsView}) => useChatSettings({
    client, workspace:'ws', session:'ses', active:false, snapshot, onPermission,
  }), {initialProps:{snapshot:undefined as ChatSettingsView | undefined}, wrapper:({children}: {children:ReactNode}) => <StrictMode>{children}</StrictMode>})
  try {
    await act(async () => {})
    rerender({snapshot:value})
    await act(async () => resolve(value))
    expect(result.current.value).toEqual(value)
    expect(chatSettings).toHaveBeenCalledTimes(1)
    expect(providerSettings).toHaveBeenCalledTimes(1)
    rerender({snapshot:undefined})
    rerender({snapshot:value})
    expect(chatSettings).toHaveBeenCalledTimes(1)
  } finally {unmount()}
})

it('follows an in-flight older load once when the snapshot reports a newer revision', async () => {
  let resolve!: (settings: ChatSettingsView) => void
  const newer = {...value, documents:{...value.documents, session:{...value.documents.session, revision:2}}}
  const chatSettings = vi.fn(async () => newer)
    .mockImplementationOnce(() => new Promise(done => {resolve = done}))
  const client = {chatSettings, providerSettings:async () => catalog} as unknown as ApiClient
  const onPermission = vi.fn()
  const {result, rerender, unmount} = renderHook(({snapshot}: {snapshot?: ChatSettingsView}) => useChatSettings({
    client, workspace:'ws', session:'ses', active:false, snapshot, onPermission,
  }), {initialProps:{snapshot:undefined as ChatSettingsView | undefined}})
  try {
    await act(async () => {})
    rerender({snapshot:newer})
    await act(async () => resolve(value))
    expect(result.current.value).toEqual(newer)
    expect(chatSettings).toHaveBeenCalledTimes(2)
  } finally {unmount()}
})

it('clears the read error when a retry succeeds', async () => {
  const chatSettings = vi.fn(async () => value).mockRejectedValueOnce(new Error('unavailable'))
  const client = {chatSettings, providerSettings:async () => catalog} as unknown as ApiClient
  const onPermission = vi.fn()
  const {result, unmount} = renderHook(() => useChatSettings({
    client, workspace:'ws', session:'ses', active:false, onPermission,
  }))
  try {
    await waitFor(() => expect(result.current.error).toBe('无法读取会话设置'))
    await act(async () => window.dispatchEvent(new Event('focus')))
    expect(result.current.value).toEqual(value)
    expect(result.current.error).toBe('')
  } finally {unmount()}
})
