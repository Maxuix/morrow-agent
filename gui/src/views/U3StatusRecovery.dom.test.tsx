// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { ApiClient } from '../api/client'
import type { ActivityItem } from '../api/activity'
import type { AttachmentWire } from '../api/attachments'
import type { ChatCapabilities, ChatSnapshot, RecoveryStatus, TimelineItem, WorkflowCardView } from '../api/chat'
import type { ProviderSettingsView } from '../api/settings'
import type { TaskResultWire, TaskRunStatus, TaskRunWire } from '../api/types'
import { DraftStorage } from '../state/chat'
import { FileBufferStore } from '../state/fileBuffer'
import { InspectorStore } from '../state/inspector'
import { SyncStore } from '../state/sync'
import { TaskPlanStore } from '../state/taskPlan'
import { ActivityTimeline } from './ActivityTimeline'
import { ChatMessage } from './ChatMessage'
import { SessionChat } from './ChatSession'
import { ProviderSettings } from './ProviderSettings'
import { RecoveryBanner } from './RecoveryBanner'
import { resultStatusLabel } from './TaskResultMessage'

const WORKSPACE_ID = 'ws_u3'
const SESSION_ID = 'ses_u3'

const CAPABILITIES: ChatCapabilities = {
  interaction_protocol_version: 1,
  workspace_id: WORKSPACE_ID,
  features: {
    chat: { available: true },
    attachments: { available: true },
  },
  attachment_limits: {
    file_bytes: 1024 * 1024,
    message_files: 5,
    text_chars: 20000,
    pdf_pages: 10,
    media_types: ['text/plain'],
  },
  limits: { text_chars: 4096 },
  execution_ready: true,
}

function makeProviderCatalog(
  configured: boolean,
  lastTest: ProviderSettingsView['providers'][number]['last_test'] = null,
): ProviderSettingsView {
  return {
    revision: configured ? 2 : 1,
    active_model: configured ? { provider_id: 'local', model_id: 'alpha' } : null,
    adapters: [{ adapter_id: 'openai_compatible', discovery: false, reasoning_efforts: ['medium'] }],
    presets: [],
    providers: configured
      ? [
          {
            provider_id: 'local',
            adapter: 'openai_compatible',
            base_url: 'http://127.0.0.1:11434/v1',
            credential_status: 'unchecked',
            last_test: lastTest,
            models: [
              {
                model_id: 'alpha',
                api_model_id: 'alpha',
                capabilities: null,
                effective_capabilities: {
                  reasoning_efforts: ['medium'],
                  input_types: ['text'],
                  tool_protocol: 'tools',
                },
              },
            ],
          },
        ]
      : [],
  }
}

function makeSettingsResponse(configured: boolean) {
  const model = configured ? { provider_id: 'local', model_id: 'alpha' } : null
  const settings = { model, generation: null, permission: 'manual' as const }
  const doc = { settings, revision: configured ? 2 : 1 }
  return {
    effective: settings,
    sources: {
      model: { scope: configured ? 'global' : 'none', revision: doc.revision },
      generation: { scope: 'none', revision: doc.revision },
      permission: { scope: 'global', revision: doc.revision },
    },
    documents: { session: doc, workspace: doc, global: doc },
    permission_presets: [
      { preset: 'manual' as const, label: '直接在当前项目内执行并按策略询问高风险操作', available: true, reason: null },
    ],
  }
}

function makeTask(status: TaskRunStatus, rowVersion = 1): TaskRunWire {
  return {
    task_run_id: 'task_u3_0001',
    session_id: SESSION_ID,
    purpose: 'user',
    status,
    attempt: 1,
    row_version: rowVersion,
    created_at: '2026-12-13T10:00:00Z',
    updated_at: '2026-12-13T10:01:00Z',
    accepted_at: null,
    closed_at: null,
  }
}

class FakeWebSocket {
  onopen?: () => void
  onmessage?: (event: { data: string }) => void
  onclose?: () => void

  constructor(url: string) {
    queueMicrotask(() => {
      this.onopen?.()
      if (url.includes('/events/stream')) {
        this.onmessage?.({ data: JSON.stringify({ type: 'hello', latest_cursor: 0 }) })
      } else if (url.includes('activity')) {
        this.onmessage?.({ data: JSON.stringify({ type: 'heartbeat', stream_epoch: 'act_u3', sequence: 0 }) })
      } else {
        this.onmessage?.({
          data: JSON.stringify({
            type: 'hello',
            workspace_id: WORKSPACE_ID,
            session_id: SESSION_ID,
            stream_epoch: 'epoch_u3',
            sequence: 0,
          }),
        })
      }
    })
  }
  send() {}
  close() {}
}

class FakeEventSource {
  onopen?: () => void
  onmessage?: (event: { data: string }) => void
  onerror?: () => void

  constructor() {
    queueMicrotask(() => this.onopen?.())
  }
  addEventListener() {}
  removeEventListener() {}
  close() {}
}

describe('U3 连接、恢复与验收 regression suite', () => {
  beforeEach(() => {
    if (typeof HTMLDialogElement.prototype.showModal !== 'function') {
      HTMLDialogElement.prototype.showModal = function showModal() {}
      HTMLDialogElement.prototype.close = function close() {}
    }
    vi.stubGlobal('matchMedia', vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })))
    sessionStorage.clear()
    window.location.hash = ''
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    sessionStorage.clear()
    window.location.hash = ''
  })

  it('R1: shows 本地服务已连接 + 还没有可用模型 + 连接模型, preserves 2-line draft, attachment, cursor & workspace without sending', async () => {
    const user = userEvent.setup()
    let providersCatalog = makeProviderCatalog(false)
    let configured = false
    let sendCount = 0
    const createdSession = {
      session_id: 'ses_r1_draft',
      lifecycle: 'active',
      health: 'ok',
      created_at: '2026-12-13T10:00:00Z',
      updated_at: '2026-12-13T10:00:00Z',
      current_task_run_id: null,
      parent_session_id: null,
    }
    const reservedAttachment: AttachmentWire = {
      attachment_id: 'att_r1_1',
      session_id: createdSession.session_id,
      name: 'spec.txt',
      media_type: 'text/plain',
      byte_size: 12,
      state: 'reserved',
      revision: 1,
      reason: null,
      reference: null,
    }
    const readyAttachment: AttachmentWire = {
      ...reservedAttachment,
      state: 'ready',
      revision: 2,
      reference: {
        version: 1,
        attachment_id: 'att_r1_1',
        content_digest: 'sha256:abc',
        representation_id: 'rep_1',
        representation_digest: 'sha256:def',
      },
      representation: {
        name: 'spec.txt',
        source_path: null,
        reading: 'inline',
        parts: [{ artifact_id: 'art_1', digest: 'sha256:abc', media_type: 'text/plain', page: null, chars: 12 }],
        previews: [],
        pages: 0,
        omitted_chars: 0,
      },
    }

    vi.stubGlobal('EventSource', FakeEventSource)
    vi.stubGlobal('WebSocket', FakeWebSocket)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      if (url.endsWith('/meta')) return Response.json({ protocol_version: 1, workspace_id: WORKSPACE_ID, latest_cursor: 0, instance_id: 'core' })
      if (url.endsWith('/workspaces')) {
        return Response.json({
          items: [{ workspace_id: WORKSPACE_ID, path: '/repo/demo', display_name: 'demo-proj', available: true, last_used_at: null, git_root: '/repo/demo' }],
          revision: 1,
        })
      }
      if (url.includes('/events?')) return Response.json({ events: [], latest_cursor: 0, has_more: false })
      if (url.endsWith('/snapshot')) return Response.json({ cursor: 0, workflow_runs: [], pending_approvals: [] })
      if (url.includes('/approvals')) return Response.json({ approvals: [] })
      if (url.includes('/changes')) return Response.json({ items: [], next_cursor: null })
      if (url.includes('/capabilities')) return Response.json(CAPABILITIES)
      if (url.endsWith('/providers') && method === 'GET') return Response.json(providersCatalog)
      if (url.endsWith('/providers') && method === 'POST') {
        configured = true
        providersCatalog = makeProviderCatalog(true, { ok: true, error_code: null, message: 'ok' })
        return Response.json(providersCatalog)
      }
      if (url.includes('/chat-settings') && method === 'GET') return Response.json(makeSettingsResponse(configured))
      if (url.includes('/sessions') && !url.includes('/sessions/') && method === 'GET') return Response.json({ sessions: [], next_cursor: null })
      if (url.endsWith('/sessions') && method === 'POST') return Response.json({ result: { session: createdSession } })
      if (url.endsWith('/attachments') && method === 'POST') return Response.json(reservedAttachment)
      if (url.includes('/attachments/att_r1_1/content') && method === 'PUT') return Response.json(readyAttachment)
      if (url.includes('/attachments/att_r1_1') && method === 'GET') return Response.json(readyAttachment)
      if (url.includes('/interactions')) {
        sendCount++
        return Response.json({}, { status: 500 })
      }
      if (url.endsWith('/orchestration-policies')) return Response.json({ items: [] })
      if (url.endsWith('/agent-presets')) return Response.json({ presets: [] })
      return Response.json({})
    }))

    render(<App />)

    expect(await screen.findByText('本地服务已连接')).toBeDefined()
    expect(await screen.findByText('还没有可用模型')).toBeDefined()
    const connectBtn = await screen.findByRole('button', { name: '连接模型' })

    const input = await screen.findByLabelText<HTMLTextAreaElement>('消息输入')
    await user.click(input)
    await user.type(input, '第一行说明\n第二行需求')
    input.setSelectionRange(5, 5)

    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')!
    const file = new File(['hello world!'], 'spec.txt', { type: 'text/plain' })
    await act(async () => {
      fireEvent.change(fileInput, { target: { files: [file] } })
    })
    await waitFor(() => expect(screen.getByText('spec.txt')).toBeDefined())
    expect(sendCount).toBe(0)

    await user.click(connectBtn)
    await waitFor(() => screen.getByRole('main', { name: '设置' }))

    const providerInput = await screen.findByLabelText('Provider ID')
    await user.type(providerInput, 'local')
    await user.type(screen.getByLabelText('服务地址'), 'http://127.0.0.1:11434/v1')
    await user.click(screen.getByRole('button', { name: '添加自定义 Provider' }))
    await waitFor(() => expect(configured).toBe(true))

    await user.click(screen.getByRole('button', { name: /返回对话/ }))
    await waitFor(() => {
      const chatInput = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
      expect(chatInput.closest('[hidden]')).toBeNull()
    })

    const restoredInput = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
    expect(restoredInput.value).toBe('第一行说明\n第二行需求')
    expect(restoredInput.selectionStart).toBe(5)
    expect(restoredInput.selectionEnd).toBe(5)
    expect(screen.getByText('spec.txt')).toBeDefined()
    expect(screen.getAllByText('demo-proj').length).toBeGreaterThan(0)
    expect(sendCount).toBe(0)
    await waitFor(() => expect(screen.queryByText('还没有可用模型')).toBeNull())
  })

  it('syncs header and card connection test results, handles structured errors without guessing, and clears errors on retry', async () => {
    const user = userEvent.setup()
    let mode: 'fail_internal' | 'fail_auth' | 'offline' | 'http_404' | 'corrupt' | 'pass' = 'fail_internal'
    let catalog = makeProviderCatalog(true, null)

    const fetchImpl: typeof fetch = async (input, init) => {
      const url = String(input)
      const method = (init?.method ?? 'GET').toUpperCase()
      if (url.endsWith('/providers') && method === 'GET') {
        return Response.json(catalog)
      }
      if (url.includes('/providers/local/test') && method === 'POST') {
        if (mode === 'offline') throw new TypeError('Failed to fetch')
        if (mode === 'http_404') return Response.json({ error: { code: 'unknown', message: 'not found' } }, { status: 404 })
        if (mode === 'corrupt') return new Response('{broken-json', { status: 200, headers: { 'content-type': 'application/json' } })
        if (mode === 'fail_internal') {
          catalog = makeProviderCatalog(true, { ok: false, error_code: 'internal', message: 'probe error' })
          return Response.json(catalog)
        }
        if (mode === 'fail_auth') {
          catalog = makeProviderCatalog(true, { ok: false, error_code: 'auth', message: 'bad key' })
          return Response.json(catalog)
        }
        catalog = makeProviderCatalog(true, { ok: true, error_code: null, message: 'ok' })
        return Response.json(catalog)
      }
      return Response.json(catalog)
    }

    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl })
    render(<ProviderSettings client={client} />)

    const testButton = await screen.findByRole('button', { name: '测试连接' })

    // 1. Structured ok=false with error_code=internal: header + card sync on 连接失败, no guessing URL/key
    await user.click(testButton)
    const headerAlert = await screen.findByRole('alert')
    expect(headerAlert.textContent).toContain('连接失败')
    expect(headerAlert.textContent).not.toContain('连接测试已完成')
    expect(headerAlert.textContent).not.toContain('凭据')
    expect(headerAlert.textContent).not.toContain('接口地址')
    expect(screen.getByText(/最近测试：连接失败/)).toBeDefined()

    // 2. Structured error_code=auth reliably distinguishes credential check in both places
    mode = 'fail_auth'
    await user.click(testButton)
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('连接失败：认证失败，请检查 API 凭据')
      expect(screen.getByText(/最近测试：连接失败：认证失败，请检查 API 凭据/)).toBeDefined()
    })

    // 3. Offline, 404 & corrupt JSON keep card synchronized with failure (never stale pass)
    for (const nextMode of ['offline', 'http_404', 'corrupt'] as const) {
      mode = nextMode
      await user.click(testButton)
      await waitFor(() => {
        expect(screen.getByRole('alert').textContent).toContain('连接失败')
        expect(screen.getByText(/最近测试：连接失败/)).toBeDefined()
      })
    }

    // 4. Retry success clears stale alert & card failure synchronously
    mode = 'pass'
    await user.click(testButton)
    await waitFor(() => {
      expect(screen.queryByRole('alert')).toBeNull()
      expect(screen.getByText('连接成功')).toBeDefined()
      expect(screen.getByText('最近测试：连接成功')).toBeDefined()
    })
  })

  it('shows structured ChatMessage failures (model_not_found, neutral invalid_response, missing classification) without guessing free text', () => {
    const fetchImpl: typeof fetch = async () => Response.json({})
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl })
    const onOpenSettings = vi.fn()
    const baseItem = (id: string, content: TimelineItem['content']): TimelineItem => ({
      workspace_id: WORKSPACE_ID,
      session_id: SESSION_ID,
      item_id: id,
      kind: 'interruption',
      order_key: [1, 1, 1, id],
      revision: 1,
      source: {},
      content,
      content_ref: null,
    })

    const { rerender } = render(
      <ChatMessage
        item={baseItem('i_404', { stop_code: 'model_not_found', finish_reason: 'error', model_id: 'offline' })}
        client={client}
        onTask={() => {}}
        onOpenSettings={onOpenSettings}
        expanded={false}
        onExpand={() => {}}
      />,
    )
    expect(screen.getAllByText('找不到模型 offline').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: '检查模型' }))
    expect(onOpenSettings).toHaveBeenCalledTimes(1)

    // Unclassified invalid_response does NOT claim "回复格式无效"
    rerender(
      <ChatMessage
        item={baseItem('i_inv', { stop_code: 'invalid_response', finish_reason: 'error' })}
        client={client}
        onTask={() => {}}
        onOpenSettings={onOpenSettings}
        expanded={false}
        onExpand={() => {}}
      />,
    )
    expect(screen.getByText('模型请求未返回有效结果，请检查模型配置或稍后重试')).toBeDefined()
    expect(screen.queryByText(/回复格式无效/)).toBeNull()

    // Explicit corrupt_response uses structured copy
    rerender(
      <ChatMessage
        item={baseItem('i_corrupt', { error_code: 'corrupt_response', finish_reason: 'error' })}
        client={client}
        onTask={() => {}}
        onOpenSettings={onOpenSettings}
        expanded={false}
        onExpand={() => {}}
      />,
    )
    expect(screen.getAllByText('模型响应损坏或格式无效').length).toBeGreaterThan(0)

    // Missing classification shows neutral explanation, never raw "error" or permission/model guesses
    rerender(
      <ChatMessage
        item={baseItem('i_missing', { finish_reason: 'error' })}
        client={client}
        onTask={() => {}}
        onOpenSettings={onOpenSettings}
        expanded={false}
        onExpand={() => {}}
      />,
    )
    expect(screen.getByText('本次执行未能完成，服务端未提供具体错误分类，请核对执行记录或稍后重试')).toBeDefined()
    expect(screen.queryByText(/\berror\b/)).toBeNull()
  })

  it('R6: separates resuming the original task from queued messages and preserves original task binding', async () => {
    const user = userEvent.setup()
    const commands: string[] = []
    let recoveryState: RecoveryStatus = {
      protocol_version: 1,
      display_state: 'resumable',
      owner: 'chat',
      safe_summary: '模型请求中断',
      allowed_actions: ['resume'],
      opaque_target: 'run_orig',
      opaque_target_kind: 'agent_run',
      decision_required: false,
      revision: 1,
      checks: [],
    }

    const fetchImpl: typeof fetch = async (input, init) => {
      const url = String(input)
      if (url.includes('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/settings')) return Response.json(makeSettingsResponse(true))
      if (url.endsWith('/providers')) return Response.json(makeProviderCatalog(true))
      if (url.includes('/recovery/status')) return Response.json(recoveryState)
      if (url.includes('/recovery') && init?.method === 'POST') {
        commands.push('resume_original')
        recoveryState = { ...recoveryState, display_state: 'idle', allowed_actions: [], revision: 2 }
        return Response.json({ status: 'accepted' })
      }
      if (url.endsWith('/control')) {
        const body = JSON.parse(String(init?.body ?? '{}'))
        commands.push(body.action)
        return Response.json({ status: 'accepted' })
      }
      if (url.includes('/changes')) return Response.json({ items: [], next_cursor: null })
      if (url.includes('/snapshot')) {
        return Response.json({
          stream_epoch: 'epoch_u3',
          sequence: 0,
          timeline: { items: [], has_more: false, next_cursor: null, bytes: 0 },
          queue: {
            paused: true,
            active_agent_run_id: null,
            revision: 3,
            items: [
              {
                client_message_id: 'msg_q1',
                interaction_id: 'int_q1',
                agent_run_id: null,
                turn_id: null,
                text: '排队中的第二条消息',
                intent: 'follow_up',
                status: 'queued',
                queue_position: 1,
                revision: 1,
              },
            ],
          },
          draft: null,
          event_cursor: 0,
          settings: makeSettingsResponse(true),
          session: {
            session_id: SESSION_ID,
            lifecycle: 'active',
            health: 'ok',
            created_at: '2026-12-13T10:00:00Z',
            updated_at: '2026-12-13T10:00:00Z',
            current_task_run_id: null,
            parent_session_id: null,
          },
          execution: {
            state: recoveryState.display_state === 'idle' ? 'idle' : 'needs_recovery',
            owner: 'chat',
            phase: null,
            agent_run_id: 'run_orig',
            workflow_run_id: null,
            root_session_id: SESSION_ID,
            leaf: true,
            node_run_ids: [],
            planning_operation_id: null,
            allowed_actions: [],
            accepts_chat_input: true,
            protocol_version: 1,
            revision: 1,
            updated_at: '2026-12-13T10:00:00Z',
            executions: [],
          },
        } satisfies ChatSnapshot)
      }
      return Response.json({})
    }

    vi.stubGlobal('WebSocket', FakeWebSocket)
    const client = new ApiClient({ baseUrl: '', token: '', workspaceId: WORKSPACE_ID, fetchImpl })
    const syncStore = new SyncStore({ client, token: '' })
    const drafts = new DraftStorage(sessionStorage)
    const planStore = new TaskPlanStore(client, WORKSPACE_ID, SESSION_ID)
    const inspector = new InspectorStore()
    const fileBuffers = new FileBufferStore(client)

    render(
      <SessionChat
        client={client}
        store={syncStore}
        capabilities={CAPABILITIES}
        sessionId={SESSION_ID}
        drafts={drafts}
        planStore={planStore}
        planHandoff={{ current: null }}
        inspector={inspector}
        fileBuffers={fileBuffers}
        onSessionUpserted={() => {}}
        onFork={() => {}}
        onSelectSession={() => {}}
        onNew={async () => {}}
        onSettings={() => {}}
        onWorkflowEdit={() => {}}
        onNavigate={() => {}}
      />,
    )

    expect(await screen.findByText('继续原任务将沿用原任务设置。另有 1 条排队消息，请留意队列状态。')).toBeDefined()
    expect(screen.getByText(/排队消息已暂停（1 条）/)).toBeDefined()
    expect(screen.queryByRole('button', { name: '恢复排队消息' })).toBeNull()
    expect(screen.getByText(/请先恢复中断的对话/)).toBeDefined()
    expect(screen.getByRole('button', { name: '继续上次对话' })).toBeDefined()

    await user.click(screen.getByRole('button', { name: '继续上次对话' }))
    expect(commands).toContain('resume_original')
    await user.click(await screen.findByRole('button', { name: '恢复排队消息' }))
    expect(commands).toContain('continue_queue')
  })

  it('merges completion + acceptance status cleanly and separates ordinary replies from file tasks', async () => {
    const user = userEvent.setup()
    let taskState = makeTask('ready_for_acceptance', 1)
    let mode: 'ordinary' | 'file_task' = 'ordinary'
    const taskActionUrls: string[] = []

    const makeResultWire = (withFiles: boolean): TaskResultWire => ({
      outcome_id: 'out_1',
      task_run_id: taskState.task_run_id,
      workflow_run_id: null,
      summary: withFiles ? '已修改 src/app.ts' : '普通文本答复完成。',
      result_status: 'succeeded',
      task_status: taskState.status,
      trigger: 'turn_stop',
      version: 1,
      truncated: false,
      body: {
        kind: 'text',
        text: withFiles ? '已更新 `src/app.ts`。' : '这是普通问答回复，没有改动工作区文件。',
        truncated: false,
        content_complete: true,
      },
      body_ref: null,
      sections: [],
      files: withFiles
        ? [
            {
              role: 'changed',
              kind: 'workspace_file',
              source: 'task_evidence',
              label: 'src/app.ts',
              path: 'src/app.ts',
              artifact_id: null,
              availability: 'available',
              mime: 'text/typescript',
              byte_size: 42,
              inherited: false,
              node_id: null,
              output_slot: null,
              resource_count: 0,
              note: null,
            },
          ]
        : [],
      notes: [],
    })

    const makeResultItem = (withFiles: boolean): TimelineItem => ({
      workspace_id: WORKSPACE_ID,
      session_id: SESSION_ID,
      item_id: 'item_res_1',
      kind: 'result',
      order_key: [1, 1, 1, 'item_res_1'],
      revision: 1,
      source: { task_run_id: taskState.task_run_id },
      content: null,
      content_ref: null,
      result: makeResultWire(withFiles),
    })

    const fetchImpl: typeof fetch = async input => {
      const url = String(input)
      if (url.includes('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/settings')) return Response.json(makeSettingsResponse(true))
      if (url.endsWith('/providers')) return Response.json(makeProviderCatalog(true))
      if (url.includes('/changes')) {
        return Response.json(
          mode === 'file_task'
            ? {
                items: [
                  { change_id: 'chg_1', path: 'src/app.ts', kind: 'modified' },
                  { change_id: 'chg_2', path: 'src/util.ts', kind: 'modified' },
                ],
                next_cursor: null,
              }
            : { items: [], next_cursor: null },
        )
      }
      if (url.includes(`/tasks/${taskState.task_run_id}/`)) {
        taskActionUrls.push(url)
        const nextStatus: TaskRunStatus = url.endsWith('/accept') ? 'accepted' : 'open'
        taskState = makeTask(nextStatus, taskState.row_version + 1)
        return Response.json({ result: { task: taskState } })
      }
      if (url.includes('/snapshot')) {
        return Response.json({
          stream_epoch: 'epoch_u3',
          sequence: 0,
          timeline: { items: [makeResultItem(mode === 'file_task')], has_more: false, next_cursor: null, bytes: 0 },
          queue: { paused: false, active_agent_run_id: null, revision: 1, items: [] },
          draft: null,
          event_cursor: 0,
          settings: makeSettingsResponse(true),
          session: {
            session_id: SESSION_ID,
            lifecycle: 'active',
            health: 'ok',
            created_at: '2026-12-13T10:00:00Z',
            updated_at: '2026-12-13T10:00:00Z',
            current_task_run_id: taskState.task_run_id,
            parent_session_id: null,
          },
          acceptance_tasks:
            taskState.status === 'ready_for_acceptance'
              ? [{ task: taskState, summary: null, workflow_run_id: null }]
              : [],
        } satisfies ChatSnapshot)
      }
      return Response.json({})
    }

    vi.stubGlobal('WebSocket', FakeWebSocket)
    const client = new ApiClient({ baseUrl: '', token: '', workspaceId: WORKSPACE_ID, fetchImpl })

    expect(resultStatusLabel(makeResultWire(false))).toBe('执行完成，等待验收')

    const actItem: ActivityItem = {
      schema_version: 1,
      activity_id: 'act_1',
      revision: 1,
      kind: 'tool',
      state: 'succeeded',
      origin: 'tool_executor',
      availability: 'live',
      safe_title: '读取 README.md',
      truncated: false,
      started_at: '2026-12-13T10:00:00Z',
      updated_at: '2026-12-13T10:00:01Z',
      ended_at: '2026-12-13T10:00:01Z',
      preview_ref: null,
      identity: {
        workspace_id: WORKSPACE_ID,
        root_session_id: SESSION_ID,
        turn_id: 'turn_1',
        source_session_id: SESSION_ID,
      },
      payload: { kind: 'tool', tool_name: 'read_file' },
    }
    const activityRender = render(
      <ActivityTimeline
        client={client}
        run={{ key: 'turn:turn_1', items: [actItem] }}
        content={{}}
        status="live"
        connection="live"
        stages={[]}
        busy={false}
        frozen={false}
        ownerStatus="completed"
        awaitingAcceptance
        nodeExecution={() => null}
        approvals={[]}
        workspace={WORKSPACE_ID}
        onApprovalSettled={() => {}}
      />,
    )
    expect(screen.getAllByText(/执行完成，等待验收/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/^已完成/)).toBeNull()
    activityRender.unmount()

    // 1. Ordinary reply: inline actions beside result, merged status, zero change count omitted
    const syncStore = new SyncStore({ client, token: '' })
    const drafts = new DraftStorage(sessionStorage)
    const planStore = new TaskPlanStore(client, WORKSPACE_ID, SESSION_ID)
    const inspector = new InspectorStore()
    const fileBuffers = new FileBufferStore(client)

    const chatRender = render(
      <SessionChat
        client={client}
        store={syncStore}
        capabilities={CAPABILITIES}
        sessionId={SESSION_ID}
        drafts={drafts}
        planStore={planStore}
        planHandoff={{ current: null }}
        inspector={inspector}
        fileBuffers={fileBuffers}
        onSessionUpserted={() => {}}
        onFork={() => {}}
        onSelectSession={() => {}}
        onNew={async () => {}}
        onSettings={() => {}}
        onWorkflowEdit={() => {}}
        onNavigate={() => {}}
      />,
    )

    const resultArticle = await waitFor(() => {
      const el = chatRender.container.querySelector('article[data-kind="result"]')
      if (!el) throw new Error('waiting for result article')
      return el as HTMLElement
    })
    expect(within(resultArticle).getByText('执行完成，等待验收')).toBeDefined()
    expect(within(resultArticle).queryByText('已完成')).toBeNull()
    expect(within(resultArticle).queryByText(/个文件的改动|项文件变更/)).toBeNull()
    expect(within(resultArticle).getByRole('button', { name: '接受结果' })).toBeDefined()
    expect(within(resultArticle).getByRole('button', { name: '退回修正' })).toBeDefined()
    expect(within(resultArticle).queryByRole('button', { name: /查看变更|查看 .* 个文件的改动/ })).toBeNull()
    expect(within(resultArticle).getByRole('button', { name: '追问此结果' })).toBeDefined()
    expect(screen.queryByRole('group', { name: '待验收' })).toBeNull()

    await user.click(within(resultArticle).getByRole('button', { name: '追问此结果' }))
    expect(screen.getByLabelText<HTMLTextAreaElement>('消息输入').value).toContain('请基于此结果继续：')

    chatRender.unmount()

    // 2. File task: shows real change count button (查看 2 个文件的改动) + 退回修正 works
    mode = 'file_task'
    taskState = makeTask('ready_for_acceptance', 1)
    const fileChatRender = render(
      <SessionChat
        client={client}
        store={new SyncStore({ client, token: '' })}
        capabilities={CAPABILITIES}
        sessionId={SESSION_ID}
        drafts={new DraftStorage(sessionStorage)}
        planStore={new TaskPlanStore(client, WORKSPACE_ID, SESSION_ID)}
        planHandoff={{ current: null }}
        inspector={new InspectorStore()}
        fileBuffers={new FileBufferStore(client)}
        onSessionUpserted={() => {}}
        onFork={() => {}}
        onSelectSession={() => {}}
        onNew={async () => {}}
        onSettings={() => {}}
        onWorkflowEdit={() => {}}
        onNavigate={() => {}}
      />,
    )
    const fileArticle = await waitFor(() => {
      const el = fileChatRender.container.querySelector('article[data-kind="result"]')
      if (!el || !el.textContent?.includes('查看 2 个文件的改动')) throw new Error('waiting for file changes')
      return el as HTMLElement
    })
    expect(within(fileArticle).getByText('执行完成，等待验收')).toBeDefined()
    expect(within(fileArticle).getByRole('button', { name: '查看 2 个文件的改动' })).toBeDefined()

    await user.click(within(fileArticle).getByRole('button', { name: '退回修正' }))
    await waitFor(() => expect(taskActionUrls.some(url => url.endsWith(`/tasks/${taskState.task_run_id}/resume`))).toBe(true))
  })

  it('RecoveryBanner distinguishes retrying original task from queued messages', () => {
    const client = new ApiClient({ baseUrl: '', token: '' })
    render(
      <RecoveryBanner
        client={client}
        workspace={WORKSPACE_ID}
        session={SESSION_ID}
        queuedCount={2}
        status={{
          protocol_version: 1,
          display_state: 'paused',
          owner: 'workflow',
          safe_summary: '工作流已暂停',
          allowed_actions: ['resume'],
          opaque_target: 'wrun_1',
          opaque_target_kind: 'workflow_run',
          decision_required: false,
          revision: 1,
          checks: [],
        }}
        onChanged={() => {}}
        onNewSession={() => {}}
      />,
    )
    expect(screen.getByText('继续原任务：将从暂停处继续原工作流；另有 2 条排队消息，请留意队列状态。')).toBeDefined()
  })

  it('merges WorkflowCard completion + acceptance status, shows inline accept & real changes, and clears recovery probe errors on retry', async () => {
    const user = userEvent.setup()
    let wfTask = { ...makeTask('ready_for_acceptance', 1), task_run_id: 'task_wf_1' }
    const acceptedUrls: string[] = []
    let recoveryFails = true

    const card: WorkflowCardView = {
      client_message_id: 'msg_wf_1',
      position: 1,
      text: '构建并验证改动',
      status: 'settled',
      workflow_run_id: 'wrun_1',
      task_run_id: wfTask.task_run_id,
      run_status: 'completed',
      outcome: { summary: "Workflow 'build' completed with result succeeded.", task_status: 'ready_for_acceptance' },
      workflow: { workflow_definition_id: 'build', workflow_revision_id: 'wrev_1' },
    }

    const fetchImpl: typeof fetch = async input => {
      const url = String(input)
      if (url.includes('/capabilities')) return Response.json(CAPABILITIES)
      if (url.includes('/settings')) return Response.json(makeSettingsResponse(true))
      if (url.endsWith('/providers')) return Response.json(makeProviderCatalog(true))
      if (url.includes('/workflow-interactions')) return Response.json({ items: [card], next_cursor: null })
      if (url.includes('/changes')) {
        return Response.json({
          items: [{ change_id: 'chg_wf_1', path: 'README.md', kind: 'modified' }],
          next_cursor: null,
        })
      }
      if (url.includes('/recovery/status')) {
        if (recoveryFails) throw new TypeError('Failed to fetch')
        return Response.json({
          protocol_version: 1,
          display_state: 'paused',
          owner: 'workflow',
          safe_summary: '排队消息暂停',
          allowed_actions: ['resume'],
          opaque_target: 'wrun_1',
          opaque_target_kind: 'workflow_run',
          decision_required: false,
          revision: 1,
          checks: [],
        } satisfies RecoveryStatus)
      }
      if (url.includes(`/tasks/${wfTask.task_run_id}/accept`)) {
        acceptedUrls.push(url)
        wfTask = { ...wfTask, status: 'accepted', row_version: wfTask.row_version + 1 }
        return Response.json({ result: { task: wfTask } })
      }
      if (url.includes('/snapshot')) {
        return Response.json({
          stream_epoch: 'epoch_u3',
          sequence: 0,
          timeline: { items: [], has_more: false, next_cursor: null, bytes: 0 },
          queue: { paused: true, active_agent_run_id: null, revision: 1, items: [] },
          draft: null,
          event_cursor: 0,
          settings: makeSettingsResponse(true),
          session: {
            session_id: SESSION_ID,
            lifecycle: 'active',
            health: 'ok',
            created_at: '2026-12-13T10:00:00Z',
            updated_at: '2026-12-13T10:00:00Z',
            current_task_run_id: wfTask.task_run_id,
            parent_session_id: null,
          },
          acceptance_tasks:
            wfTask.status === 'ready_for_acceptance'
              ? [{ task: wfTask, summary: "Workflow 'build' completed with result succeeded.", workflow_run_id: 'wrun_1' }]
              : [],
        } satisfies ChatSnapshot)
      }
      return Response.json({})
    }

    vi.stubGlobal('WebSocket', FakeWebSocket)
    const client = new ApiClient({ baseUrl: '', token: '', workspaceId: WORKSPACE_ID, fetchImpl })

    const view = render(
      <SessionChat
        client={client}
        store={new SyncStore({ client, token: '' })}
        capabilities={CAPABILITIES}
        sessionId={SESSION_ID}
        drafts={new DraftStorage(sessionStorage)}
        planStore={new TaskPlanStore(client, WORKSPACE_ID, SESSION_ID)}
        planHandoff={{ current: null }}
        inspector={new InspectorStore()}
        fileBuffers={new FileBufferStore(client)}
        onSessionUpserted={() => {}}
        onFork={() => {}}
        onSelectSession={() => {}}
        onNew={async () => {}}
        onSettings={() => {}}
        onWorkflowEdit={() => {}}
        onNavigate={() => {}}
      />,
    )

    const wfArticle = await waitFor(() => {
      const el = view.container.querySelector('article[data-kind="workflow-card"]')
      if (!el || !el.textContent?.includes('查看 1 个文件的改动')) throw new Error('waiting for workflow card')
      return el as HTMLElement
    })
    expect(within(wfArticle).getByText('工作流任务 · 执行完成，等待验收')).toBeDefined()
    expect(within(wfArticle).getByRole('button', { name: '查看 1 个文件的改动' })).toBeDefined()
    expect(within(wfArticle).queryByText('待验收')).toBeNull()
    expect(screen.queryByRole('group', { name: '待验收' })).toBeNull()
    expect(within(wfArticle).getByRole('button', { name: '接受结果' })).toBeDefined()
    expect(within(wfArticle).getByRole('button', { name: '退回修正' })).toBeDefined()

    // Trigger manual recovery probe failure -> retry success clears alert
    await user.click(screen.getByRole('button', { name: '查看恢复状态' }))
    expect(await screen.findByRole('alert')).toBeDefined()
    recoveryFails = false
    await user.click(screen.getByRole('button', { name: '查看恢复状态' }))
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())

    await user.click(within(wfArticle).getByRole('button', { name: '接受结果' }))
    await waitFor(() => expect(acceptedUrls.some(u => u.endsWith(`/tasks/${wfTask.task_run_id}/accept`))).toBe(true))
  })

  it('ProviderSettings clears initial load error when retry succeeds', async () => {
    const user = userEvent.setup()
    let failLoad = true
    const catalog = makeProviderCatalog(true, { ok: true, error_code: null, message: 'ok' })
    const fetchImpl: typeof fetch = async () => {
      if (failLoad) throw new TypeError('Failed to fetch')
      return Response.json(catalog)
    }
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl })
    render(<ProviderSettings client={client} />)

    expect(await screen.findByRole('alert')).toBeDefined()
    const retryBtn = await screen.findByRole('button', { name: '重新读取设置' })
    failLoad = false
    await user.click(retryBtn)

    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
    expect(screen.getByText('最近测试：连接成功')).toBeDefined()
  })
})
