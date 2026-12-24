// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import isolatedApproval from '../../parallel-fixtures/workflow-origin-approval-http.json'
import { ApiClient } from '../../api/client'
import type { ChatCapabilities, InteractionInput } from '../../api/chat'
import type { ChatPermissionsView, ChatSettings, ChatSettingsView, ProviderSettingsView } from '../../api/settings'
import type { SessionWire } from '../../api/types'
import { DraftStorage } from '../../state/chat'
import { SyncStore } from '../../state/sync'
import { ChatWorkspace } from '../ChatWorkspace'
import { DraftSession } from './DraftSession'

const capabilities: ChatCapabilities = {
  interaction_protocol_version: 1,
  workspace_id: 'ws_u1',
  features: {
    chat: { available: true },
    attachments: { available: true },
    workflow_chat_routing: { available: true },
  },
  task_workflow: {
    schema: 1,
    planning: true,
    start: true,
    control: true,
    pause: true,
    change: true,
    apply_change: true,
    resume: true,
    repair: true,
  },
  execution_ready: true,
  limits: { text_chars: 8000 },
}

const session: SessionWire = {
  session_id: 'ses_u1',
  lifecycle: 'active',
  health: 'ok',
  current_task_run_id: null,
  created_at: '2026-12-13T00:00:00Z',
  updated_at: '2026-12-13T00:00:00Z',
  parent_session_id: null,
}

const presets: ChatSettingsView['permission_presets'] = [
  { preset: 'manual', label: '项目写入与主机命令直接执行，部分操作需审批', available: true, reason: null },
  { preset: 'auto-safe', label: '项目写入与主机命令直接执行，自动批准安全操作', available: true, reason: null },
  { preset: 'auto-sandboxed', label: '原生沙箱自动执行', available: false, reason: '未检测到沙箱运行时' },
  { preset: 'full-access-manual', label: '完整访问，手动审批', available: true, reason: null },
]

const catalog: ProviderSettingsView = {
  revision: 1,
  active_model: { provider_id: 'lab', model_id: 'alpha' },
  adapters: [],
  presets: [],
  providers: [
    {
      provider_id: 'lab',
      adapter: 'openai',
      base_url: 'https://lab.example/v1',
      credential_status: 'unchecked',
      last_test: null,
      models: [
        {
          model_id: 'alpha',
          api_model_id: 'alpha',
          capabilities: null,
          effective_capabilities: { reasoning_efforts: ['low', 'high'], input_types: ['text'], tool_protocol: 'function' },
        },
        {
          model_id: 'atlas-reasoning-2026-standard',
          api_model_id: 'atlas-std',
          capabilities: null,
          effective_capabilities: { reasoning_efforts: ['medium', 'high'], input_types: ['text'], tool_protocol: 'function' },
        },
        {
          model_id: 'atlas-reasoning-2026-extended',
          api_model_id: 'atlas-ext',
          capabilities: null,
          effective_capabilities: { reasoning_efforts: ['low', 'high'], input_types: ['text'], tool_protocol: 'function' },
        },
      ],
    },
    {
      provider_id: 'local',
      adapter: 'openai',
      base_url: 'http://127.0.0.1:11434/v1',
      credential_status: 'unchecked',
      last_test: null,
      models: [
        {
          model_id: 'alpha',
          api_model_id: 'local-alpha',
          capabilities: null,
          effective_capabilities: { reasoning_efforts: [], input_types: ['text'], tool_protocol: 'function' },
        },
      ],
    },
    {
      provider_id: 'offline-provider',
      adapter: 'openai',
      base_url: 'https://offline.example/v1',
      credential_status: 'missing',
      last_test: null,
      models: [{ model_id: 'beta', api_model_id: 'beta', capabilities: null }],
    },
  ],
}

function makeSettingsView(overrides?: {
  session?: Partial<ChatSettings>
  workspace?: Partial<ChatSettings>
  global?: Partial<ChatSettings>
  effective?: Partial<ChatSettings>
  sources?: Partial<ChatSettingsView['sources']>
  permissionPresets?: ChatSettingsView['permission_presets']
}): ChatSettingsView {
  const sessionSettings: ChatSettings = { model: null, generation: null, permission: null, ...overrides?.session }
  const workspaceSettings: ChatSettings = { model: { provider_id: 'lab', model_id: 'alpha' }, generation: null, permission: 'manual', ...overrides?.workspace }
  const globalSettings: ChatSettings = { model: { provider_id: 'lab', model_id: 'alpha' }, generation: null, permission: 'manual', ...overrides?.global }
  const effective: ChatSettings = {
    model: sessionSettings.model ?? workspaceSettings.model ?? globalSettings.model,
    generation: sessionSettings.generation ?? workspaceSettings.generation ?? globalSettings.generation,
    permission: sessionSettings.permission ?? workspaceSettings.permission ?? globalSettings.permission ?? 'manual',
    ...overrides?.effective,
  }
  return {
    permission_presets: overrides?.permissionPresets ?? presets,
    documents: {
      session: { revision: 1, settings: sessionSettings },
      workspace: { revision: 1, settings: workspaceSettings },
      global: { revision: 1, settings: globalSettings },
    },
    effective,
    sources: {
      model: { scope: sessionSettings.model ? 'session' : 'workspace', revision: 1 },
      generation: { scope: 'adapter', revision: 0 },
      permission: { scope: sessionSettings.permission ? 'session' : 'workspace', revision: 1 },
      ...overrides?.sources,
    },
  }
}

describe('U1 unified composer selection, permissions and models (R2, R4, R5, R6)', () => {
  beforeEach(() => {
    sessionStorage.clear()
  })

  afterEach(() => {
    cleanup()
    sessionStorage.clear()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('R2: cancel permission change without writing, block IME Enter send, and send once with original permission', async () => {
    const user = userEvent.setup()
    const sent: InteractionInput[] = []
    const settingsSaves: unknown[] = []
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        if (url.endsWith('/chat-settings')) return Response.json(makeSettingsView())
        if (url.endsWith('/providers')) return Response.json(catalog)
        if (url.endsWith('/settings') && init?.method === 'POST') {
          settingsSaves.push(JSON.parse(String(init.body)))
        }
        if (url.endsWith('/interactions') && init?.method === 'POST') {
          const body = JSON.parse(String(init.body)) as InteractionInput
          sent.push(body)
          return Response.json({ receipt: { status: 'queued', client_message_id: body.client_message_id } }, { status: 202 })
        }
        return Response.json({})
      },
    })

    const drafts = new DraftStorage(sessionStorage)
    render(
      <DraftSession
        client={client}
        workspace="ws_u1"
        draftId="draft_r2"
        capabilities={capabilities}
        drafts={drafts}
        onPersistSession={async () => session}
        onSelectSession={() => {}}
        onSessionUpserted={() => {}}
      />,
    )

    const permTrigger = await screen.findByRole('button', { name: /^首轮权限：本机执行/ })
    expect(permTrigger.textContent).toContain('无系统隔离')

    // Open permission panel, inspect risk + unavailable reason, then cancel via Esc without changing anything.
    await user.click(permTrigger)
    const panel = screen.getByRole('region', { name: '权限 · 本条消息' })
    expect(within(panel).getByText('本机命令可访问项目外资源。')).toBeDefined()
    expect(within(panel).getByText('未检测到沙箱运行时')).toBeDefined()
    expect(within(panel).getByRole('button', { name: /沙箱执行/ })).toHaveProperty('disabled', true)

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('region', { name: '权限 · 本条消息' })).toBeNull()
    expect(document.activeElement).toBe(permTrigger)
    expect(settingsSaves).toEqual([])

    // IME composition confirm Enter must not submit.
    const textarea = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
    fireEvent.compositionStart(textarea)
    fireEvent.change(textarea, { target: { value: '解释启动方式' } })
    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: true, keyCode: 229 })
    expect(sent).toHaveLength(0)

    fireEvent.compositionEnd(textarea)
    await user.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(sent).toHaveLength(1))
    expect(sent[0]?.text).toBe('解释启动方式')
    expect(sent[0]?.settings).toEqual({ model: null, generation: null, permission: null })
    expect(settingsSaves).toEqual([])
  })

  it('R4/R2: labels /workflow planning path as saving to new session rather than current message only', async () => {
    const user = userEvent.setup()
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/chat-settings')) return Response.json(makeSettingsView())
        if (url.endsWith('/providers')) return Response.json(catalog)
        return Response.json({})
      },
    })
    render(
      <DraftSession
        client={client}
        workspace="ws_u1"
        draftId="draft_plan_scope"
        capabilities={capabilities}
        drafts={new DraftStorage(sessionStorage)}
        onPersistSession={async () => session}
        onSelectSession={() => {}}
        onSessionUpserted={() => {}}
      />,
    )
    const textarea = await screen.findByLabelText('消息输入')
    fireEvent.change(textarea, { target: { value: '/workflow 拆分模块' } })
    await user.click(screen.getByRole('button', { name: /^首轮权限：/ }))
    expect(screen.getByText(/选择将保存为新会话设置/)).toBeDefined()
  })

  it('R4/R5/R6: handles mutual exclusion, separate slot, Esc focus return, textarea click caret, /grant, approvals, duplicate models, and save failure in SessionChat', async () => {
    const user = userEvent.setup()
    let currentView = makeSettingsView({
      session: { model: null, permission: null },
      workspace: { model: { provider_id: 'lab', model_id: 'atlas-reasoning-2026-standard' }, permission: 'manual' },
    })
    let failNextSave = false
    const saveRequests: unknown[] = []
    const permissionsData: ChatPermissionsView = {
      run_ids: ['run_active_1'],
      next_run_cursor: null,
      snapshot: {
        agent_run_id: 'run_active_1',
        model: { provider_id: 'lab', model_id: 'atlas-reasoning-2026-standard' },
        generation: { reasoning_effort: 'high' },
        sources: {},
        permission_preset: 'manual',
        permission: null,
      },
      grants: [
        {
          grant_id: 'grant_1',
          row_version: 1,
          capabilities: ['unconfined_host_process'],
          expires_at: '2099-01-01T00:00:00Z',
          status: 'active',
        },
      ],
      next_grant_cursor: null,
      session_scopes: {
        items: [{ scope: 'session:workspace_write', revision: 2, approval_id: 'apr_scope_1' }],
        next_cursor: null,
      },
    }

    vi.stubGlobal(
      'WebSocket',
      class {
        onopen?: () => void
        onmessage?: (event: { data: string }) => void
        constructor() {
          queueMicrotask(() => this.onopen?.())
        }
        send() {
          this.onmessage?.({
            data: JSON.stringify({
              workspace_id: 'ws_u1',
              session_id: session.session_id,
              type: 'hello',
              stream_epoch: 'ep_1',
              sequence: 0,
            }),
          })
        }
        close() {}
      },
    )

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        if (url.endsWith('/capabilities')) return Response.json(capabilities)
        if (url.includes('/snapshot')) {
          return Response.json({
            session,
            stream_epoch: 'ep_1',
            sequence: 0,
            event_cursor: 0,
            draft: null,
            timeline: { items: [], next_cursor: null, has_more: false, bytes: 0 },
            queue: { items: [], revision: 1, paused: false, active_agent_run_id: 'run_active_1' },
            execution: {
              protocol_version: 1,
              owner: 'chat',
              state: 'running',
              phase: null,
              agent_run_id: 'run_active_1',
              workflow_run_id: null,
              root_session_id: null,
              leaf: false,
              node_run_ids: [],
              planning_operation_id: null,
              allowed_actions: ['pause', 'stop'],
              accepts_chat_input: true,
              executions: [],
              revision: 1,
              updated_at: '2026-12-13T00:00:00Z',
            },
            acceptance_tasks: [
              {
                task: {
                  task_run_id: 'task_u1',
                  session_id: session.session_id,
                  status: 'ready_for_acceptance',
                  row_version: 1,
                  created_at: '2026-12-13T00:00:00Z',
                  updated_at: '2026-12-13T00:00:00Z',
                },
                summary: '待验收改动',
                workflow_run_id: null,
              },
            ],
          })
        }
        if (url.includes('/approvals?')) {
          return Response.json({
            approvals: [
              {
                ...isolatedApproval.snapshot.pending_approvals[0]!,
                approval_id: 'apr_pending_1',
                workspace_id: 'ws_u1',
                session_id: session.session_id,
                origin_session_id: session.session_id,
                workflow_run_id: null,
                resolution: 'pending',
                granted_scope: null,
                expires_at: '2099-01-01T00:00:00Z',
              },
            ],
          })
        }
        if (url.endsWith('/providers')) return Response.json(catalog)
        if (url.includes('/permissions')) return Response.json(permissionsData)
        if (url.endsWith('/computer-use/settings')) {
          return Response.json({
            revision: 1,
            settings: {
              enabled: false,
              mode: 'semantic',
              max_operations: 5,
              max_run_seconds: 60,
              max_call_seconds: 15,
              max_observation_bytes: 100000,
              image_long_edge_px: 1024,
            },
            host: { status: 'unavailable', reason: 'disabled' },
            model: null,
            model_capabilities: { function_tools: true, images: false },
            model_error: null,
            required_permission: 'full-access-manual',
            configuration_scope: 'global',
            applies_to: 'future_runs',
          })
        }
        if (url.includes('/catalog/workflow-definitions')) {
          return Response.json({
            workflow_definitions: [
              { workflow_definition_id: 'wf_1', source: { name: '回归流程' }, head: { enabled: true, workflow_revision_id: 'wrev_12345678' } },
            ],
          })
        }
        if (url.includes('/approvals?')) return Response.json({ approvals: [] })
        if (url.endsWith('/workflow-interactions')) return Response.json({ items: [], next_cursor: null })
        if (url.includes('/task-plan')) return Response.json({ binding: null, draft: null, version: null, operations: [], execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] }, run: null, candidate: null, ownership: null, plan: null, allowed_actions: [], control: { state: 'none', allowed_intents: [], hint: '', resume_available: false, cancel_available: false, start_available: false, repair_available: false, target: { workflow_run_id: null, run_status: null, run_row_version: null, pause_requested: false, planning_operation_id: null, binding_id: null, binding_mode: null, draft_id: null, draft_version: null, execution_digest: null }, allowed_actions: [] } })
        if (url.endsWith(`/${session.session_id}/settings`)) {
          if (init?.method === 'POST') {
            const body = JSON.parse(String(init.body)) as { settings: ChatSettings }
            saveRequests.push(body)
            if (failNextSave) {
              failNextSave = false
              return Response.json({ error: { message: '写入冲突，请重试' } }, { status: 409 })
            }
            currentView = makeSettingsView({
              session: body.settings,
              workspace: currentView.documents.workspace.settings,
              global: currentView.documents.global.settings,
            })
            currentView.documents.session.revision += 1
          }
          return Response.json(currentView)
        }
        return Response.json({})
      },
    })

    const store = new SyncStore({ client, token: '' })
    render(
      <ChatWorkspace
        client={client}
        store={store}
        workspaceId="ws_u1"
        cursor={0}
        selected={session.session_id}
        onSelectSession={() => {}}
        onCreateSession={async () => {}}
        onSessionUpserted={() => {}}
        onSettings={() => {}}
        onWorkflowEdit={() => {}}
        onNavigate={() => {}}
      />,
    )
    await store.refreshPendingApprovals()

    // Wait for live connection & settings; verify long suffix is distinguishable when collapsed!
    const modelTrigger = await screen.findByTitle('模型与思考程度')
    await waitFor(() => expect(modelTrigger.textContent).toContain('standard'))
    const permTrigger = screen.getByTitle('会话权限预设与授权')
    expect(permTrigger.textContent).toContain('本机执行')
    expect(permTrigger.textContent).toContain('无系统隔离')

    // R5: Verify mutual exclusion across permission -> model -> plus -> command -> workflow,
    // and that the slot precedes .chat-bottom (acceptance, approvals, composer always reachable).
    await user.click(permTrigger)
    expect(screen.getByRole('region', { name: '权限 · 当前会话' })).toBeDefined()
    expect(document.querySelectorAll('.selection-panel')).toHaveLength(1)
    const slot = document.querySelector('.chat-selection-slot')!
    const bottom = document.querySelector('.chat-bottom')!
    expect(slot.compareDocumentPosition(bottom) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // Acceptance bar and composer submit buttons stay mounted and reachable outside slot.
    expect(screen.getByRole('button', { name: '接受结果' })).toBeDefined()
    expect(screen.getByRole('button', { name: '停止运行' })).toBeDefined()
    expect(screen.getByRole('button', { name: '提交补充' })).toBeDefined()

    // Switch to model -> permission closes automatically.
    await user.click(modelTrigger)
    expect(screen.queryByRole('region', { name: '权限 · 当前会话' })).toBeNull()
    expect(screen.getByRole('region', { name: '模型与思考程度' })).toBeDefined()
    expect(document.querySelectorAll('.selection-panel')).toHaveLength(1)

    // Verify running task binding separation & provider grouping & full model IDs.
    expect(screen.getByText('本次任务使用')).toBeDefined()
    expect(screen.getByText('新消息将使用')).toBeDefined()
    expect(screen.getByText((_, node) => node?.tagName === 'P' && node.textContent === '来源：本项目指定')).toBeDefined()
    const localGroup = screen.getByRole('group', { name: 'local' })
    const labGroup = screen.getByRole('group', { name: 'lab' })
    expect(within(localGroup).getByRole('button', { name: /^alpha/ })).toBeDefined()
    expect(within(labGroup).getByRole('button', { name: /^alpha/ })).toBeDefined()
    expect(within(labGroup).getByRole('button', { name: /atlas-reasoning-2026-extended/ })).toBeDefined()

    // Pick local / alpha -> updates collapsed label with provider prefix `local / alpha`.
    await user.click(within(localGroup).getByRole('button', { name: /^alpha/ }))
    await waitFor(() => expect(modelTrigger.textContent).toContain('local / alpha'))

    // Reopen model -> test save failure rollback and error reporting, then Esc returns focus to trigger.
    await user.click(modelTrigger)
    expect(screen.getByText((_, node) => node?.tagName === 'P' && node.textContent === '来源：当前会话单独指定')).toBeDefined()
    failNextSave = true
    await user.click(within(screen.getByRole('group', { name: 'lab' })).getByRole('button', { name: /atlas-reasoning-2026-extended/ }))
    await screen.findByRole('alert')
    expect(screen.getByText(/当前生效模型仍为：local \/ alpha/)).toBeDefined()
    await user.keyboard('{Escape}')
    expect(document.activeElement).toBe(modelTrigger)

    // Open + -> switch to workflow -> switch to + -> command -> Esc back to + trigger.
    const plusTrigger = screen.getByRole('button', { name: '添加内容' })
    await user.click(plusTrigger)
    expect(screen.getByRole('menu', { name: '输入工具' })).toBeDefined()
    await user.click(screen.getByRole('menuitem', { name: '使用已发布工作流' }))
    expect(screen.queryByRole('menu', { name: '输入工具' })).toBeNull()
    expect(await screen.findByRole('dialog', { name: '选择已发布工作流' })).toBeDefined()
    await user.click(plusTrigger)
    await user.click(screen.getByRole('menuitem', { name: /查看命令/ }))
    expect(screen.getByRole('region', { name: '命令菜单' })).toBeDefined()
    await user.keyboard('{Escape}')
    expect(document.activeElement).toBe(plusTrigger)

    // Click back into textarea closes open panel without moving caret.
    const textarea = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
    fireEvent.change(textarea, { target: { value: 'hello world' } })
    await user.click(permTrigger)
    expect(screen.getByRole('region', { name: '权限 · 当前会话' })).toBeDefined()
    textarea.setSelectionRange(5, 5)
    fireEvent.click(textarea)
    expect(screen.queryByRole('region', { name: '权限 · 当前会话' })).toBeNull()
    expect(textarea.selectionStart).toBe(5)
    expect(textarea.selectionEnd).toBe(5)

    // R4: Select full-access-manual -> stays open, does NOT auto-check Host, exposes Host + global desktop toggle.
    await user.click(permTrigger)
    await user.click(screen.getByRole('button', { name: /完整访问/ }))
    await waitFor(() => expect(screen.getByRole('checkbox', { name: '允许本次运行使用 Host' })).toBeDefined())
    expect((screen.getByRole('checkbox', { name: '允许本次运行使用 Host' }) as HTMLInputElement).checked).toBe(false)
    expect(screen.getByText(/启用桌面功能（全局）/)).toBeDefined()
    expect(screen.getByText(/当前会话有 1 项操作等待审批/)).toBeDefined()

    // R4: /grant focuses authorization section directly.
    await user.keyboard('{Escape}')
    fireEvent.change(textarea, { target: { value: '/grant' } })
    fireEvent.keyDown(textarea, { key: 'Enter', isComposing: false })
    await waitFor(() => expect(screen.getByRole('region', { name: '权限 · 当前会话' })).toBeDefined())
    await waitFor(() => expect(document.activeElement).toBe(screen.getByLabelText('管理授权')))

    // R6: Inherit clears session model & generation back to workspace default.
    await user.click(modelTrigger)
    await user.click(screen.getByRole('button', { name: '恢复继承' }))
    await waitFor(() => expect(saveRequests.at(-1)).toMatchObject({ settings: { model: null, generation: null } }))
  })

  it('R6: shows fallback without guessing when task is paused/interrupted and agent_run_id is absent', async () => {
    const user = userEvent.setup()
    vi.stubGlobal(
      'WebSocket',
      class {
        onopen?: () => void
        onmessage?: (event: { data: string }) => void
        constructor() {
          queueMicrotask(() => this.onopen?.())
        }
        send() {
          this.onmessage?.({
            data: JSON.stringify({
              workspace_id: 'ws_u1',
              session_id: session.session_id,
              type: 'hello',
              stream_epoch: 'ep_1',
              sequence: 0,
            }),
          })
        }
        close() {}
      },
    )

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/capabilities')) return Response.json(capabilities)
        if (url.includes('/snapshot')) {
          return Response.json({
            session,
            stream_epoch: 'ep_1',
            sequence: 0,
            event_cursor: 0,
            draft: null,
            timeline: { items: [], next_cursor: null, has_more: false, bytes: 0 },
            queue: { items: [], revision: 1, paused: true, active_agent_run_id: null },
            execution: {
              protocol_version: 1,
              owner: 'chat',
              state: 'paused',
              phase: null,
              agent_run_id: null,
              workflow_run_id: null,
              root_session_id: null,
              leaf: false,
              node_run_ids: [],
              planning_operation_id: null,
              allowed_actions: ['resume'],
              accepts_chat_input: true,
              executions: [],
              revision: 1,
              updated_at: '2026-12-13T00:00:00Z',
            },
          })
        }
        if (url.endsWith('/providers')) return Response.json(catalog)
        if (url.endsWith(`/${session.session_id}/settings`)) {
          return Response.json(makeSettingsView({ session: { model: { provider_id: 'local', model_id: 'alpha' } } }))
        }
        if (url.includes('/permissions')) {
          return Response.json({
            run_ids: ['run_older'],
            next_run_cursor: null,
            snapshot: {
              agent_run_id: 'run_older',
              model: { provider_id: 'lab', model_id: 'alpha' },
              generation: {},
              sources: {},
              permission_preset: 'manual',
              permission: null,
            },
            grants: [],
            next_grant_cursor: null,
            session_scopes: { items: [], next_cursor: null },
          })
        }
        if (url.endsWith('/recovery/status')) {
          return Response.json({
            protocol_version: 1,
            owner: 'chat',
            display_state: 'paused',
            safe_summary: '已暂停',
            allowed_actions: [],
            decision_required: false,
            revision: 1,
            opaque_target: 'turn_1',
            opaque_target_kind: 'agent_run',
            checks: [],
          })
        }
        if (url.includes('/approvals?')) return Response.json({ approvals: [] })
        if (url.endsWith('/workflow-interactions')) return Response.json({ items: [], next_cursor: null })
        if (url.includes('/task-plan')) return Response.json({ binding: null, draft: null, version: null, operations: [], execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] }, run: null, candidate: null, ownership: null, plan: null, allowed_actions: [], control: { state: 'none', allowed_intents: [], hint: '', resume_available: false, cancel_available: false, start_available: false, repair_available: false, target: { workflow_run_id: null, run_status: null, run_row_version: null, pause_requested: false, planning_operation_id: null, binding_id: null, binding_mode: null, draft_id: null, draft_version: null, execution_digest: null }, allowed_actions: [] } })
        return Response.json({})
      },
    })

    const store = new SyncStore({ client, token: '' })
    render(
      <ChatWorkspace
        client={client}
        store={store}
        workspaceId="ws_u1"
        cursor={0}
        selected={session.session_id}
        onSelectSession={() => {}}
        onCreateSession={async () => {}}
        onSessionUpserted={() => {}}
        onSettings={() => {}}
        onWorkflowEdit={() => {}}
        onNavigate={() => {}}
      />,
    )
    await store.refreshPendingApprovals()

    const modelTrigger = await screen.findByTitle('模型与思考程度')
    await user.click(modelTrigger)
    const note = screen.getByRole('note', { name: '运行与新消息设置区分' })
    expect(within(note).getByText('中断任务将沿用')).toBeDefined()
    expect(within(note).getByText('继续使用原任务设置')).toBeDefined()
    expect(within(note).getByText('新消息将使用')).toBeDefined()
    expect(within(note).getByText('local / alpha')).toBeDefined()
  })

  it('R5: switches to independent selection sheet on low height and preserves draft text, cursor, and scroll', async () => {
    const user = userEvent.setup()
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/chat-settings')) return Response.json(makeSettingsView())
        if (url.endsWith('/providers')) return Response.json(catalog)
        return Response.json({})
      },
    })

    render(
      <DraftSession
        client={client}
        workspace="ws_u1"
        draftId="draft_sheet"
        capabilities={capabilities}
        drafts={new DraftStorage(sessionStorage)}
        onPersistSession={async () => session}
        onSelectSession={() => {}}
        onSessionUpserted={() => {}}
      />,
    )

    const workspaceEl = await screen.findByLabelText('中心 Chat')
    const headerEl = workspaceEl.querySelector('.chat-session-header')!
    const bottomEl = workspaceEl.querySelector('.chat-bottom')!
    const transcriptEl = screen.getByLabelText<HTMLDivElement>('对话历史')
    const textarea = screen.getByLabelText<HTMLTextAreaElement>('消息输入')

    vi.spyOn(workspaceEl, 'getBoundingClientRect').mockReturnValue({ height: 320, width: 390, top: 0, left: 0, right: 390, bottom: 320, x: 0, y: 0, toJSON: () => {} })
    vi.spyOn(headerEl, 'getBoundingClientRect').mockReturnValue({ height: 52, width: 390, top: 0, left: 0, right: 390, bottom: 52, x: 0, y: 0, toJSON: () => {} })
    vi.spyOn(bottomEl, 'getBoundingClientRect').mockReturnValue({ height: 180, width: 390, top: 140, left: 0, right: 390, bottom: 320, x: 0, y: 140, toJSON: () => {} })
    Object.defineProperty(transcriptEl, 'scrollHeight', { value: 600, configurable: true })
    transcriptEl.scrollTop = 120

    fireEvent.change(textarea, { target: { value: '第一行\n第二行' } })
    textarea.focus()
    textarea.setSelectionRange(2, 2)

    await user.click(screen.getByRole('button', { name: /^首轮权限：/ }))
    const backBtn = await screen.findByRole('button', { name: '返回草稿' })
    expect(document.querySelector('.chat-selection-sheet')).toBeTruthy()
    expect(transcriptEl.hasAttribute('hidden')).toBe(true)
    expect(bottomEl.hasAttribute('hidden')).toBe(true)
    // Real hidden elements report zero height on the next observer pass.
    vi.mocked(bottomEl.getBoundingClientRect).mockReturnValue(new DOMRect())
    fireEvent(window, new Event('resize'))
    expect(screen.getByRole('button', { name: '返回草稿' })).toBe(backBtn)
    expect(scrollIntoView).toHaveBeenCalled()

    await user.click(backBtn)
    expect(document.querySelector('.chat-selection-sheet')).toBeNull()
    expect(transcriptEl.hasAttribute('hidden')).toBe(false)
    expect(bottomEl.hasAttribute('hidden')).toBe(false)
    expect(textarea.value).toBe('第一行\n第二行')
    expect(textarea.selectionStart).toBe(2)
    expect(textarea.selectionEnd).toBe(2)
    expect(transcriptEl.scrollTop).toBe(120)
  })

  it('02.4 & 02.1: compares permissions on three axes, warns on widening to full access, and keeps 320px narrow input usable', async () => {
    const user = userEvent.setup()
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/chat-settings')) return Response.json(makeSettingsView())
        if (url.endsWith('/providers')) return Response.json(catalog)
        return Response.json({})
      },
    })
    const drafts = new DraftStorage(sessionStorage)
    render(
      <DraftSession
        client={client}
        workspace="ws_u1"
        draftId="draft_024_021"
        capabilities={capabilities}
        drafts={drafts}
        onPersistSession={async () => session}
        onSelectSession={() => {}}
        onSessionUpserted={() => {}}
      />,
    )

    const workspaceEl = await screen.findByLabelText('中心 Chat')
    const bottomEl = workspaceEl.querySelector<HTMLElement>('.chat-bottom')!
    const textarea = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
    const sendBtn = screen.getByRole('button', { name: '发送' })
    const permTrigger = screen.getByRole('button', { name: /^首轮权限：/ })

    vi.spyOn(workspaceEl, 'getBoundingClientRect').mockReturnValue({ height: 320, width: 320, top: 0, left: 0, right: 320, bottom: 320, x: 0, y: 0, toJSON: () => {} })
    vi.spyOn(bottomEl, 'getBoundingClientRect').mockReturnValue({ height: 180, width: 320, top: 140, left: 0, right: 320, bottom: 320, x: 0, y: 140, toJSON: () => {} })
    fireEvent.change(textarea, { target: { value: '320宽度输入草稿' } })
    expect(bottomEl.hasAttribute('hidden')).toBe(false)
    expect(textarea.hasAttribute('hidden')).toBe(false)
    expect(sendBtn.hasAttribute('disabled')).toBe(false)

    await user.click(permTrigger)
    const panel = await screen.findByRole('region', { name: '权限 · 本条消息' })
    expect(within(panel).getAllByText(/在哪里运行：/).length).toBe(4)
    expect(within(panel).getAllByText(/可以写哪里：/).length).toBe(4)
    expect(within(panel).getAllByText(/何时会再问：/).length).toBe(4)
    expect(within(panel).getByText('本机命令可访问项目外资源。')).toBeDefined()
    expect(within(panel).getByText(/扩大权限影响：/)).toBeDefined()

    await user.click(within(panel).getByRole('button', { name: /完整访问/ }))
    const updatedTrigger = screen.getByRole('button', { name: /^首轮权限：/ })
    expect(updatedTrigger.textContent).toContain('完整访问')
    expect(updatedTrigger.textContent).toContain('无系统隔离')
    await user.click(updatedTrigger)
    const reopenedPanel = await screen.findByRole('region', { name: '权限 · 本条消息' })
    expect(within(reopenedPanel).getByText('完整访问无系统隔离，可触及项目外用户文件、网络与凭据。')).toBeDefined()
    await user.click(within(reopenedPanel).getByRole('button', { name: /返回草稿|收起/ }))
    expect(screen.getByLabelText<HTMLTextAreaElement>('消息输入').value).toBe('320宽度输入草稿')
  })
})
