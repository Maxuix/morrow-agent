// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../api/client'
import type { ChatCapabilities, ChatSnapshot, TimelineItem, WorkflowCardView } from '../api/chat'
import type { TaskResultWire } from '../api/types'
import { DraftStorage } from '../state/chat'
import { FileBufferStore } from '../state/fileBuffer'
import { InspectorStore, type FileTarget } from '../state/inspector'
import { SyncStore } from '../state/sync'
import { TaskPlanStore } from '../state/taskPlan'
import { SessionChat } from './ChatSession'
import { TaskResultMessage, resultStatusLabel } from './TaskResultMessage'

const RESULT: TaskResultWire = {
  outcome_id: 'out_1',
  task_run_id: 'task_1',
  workflow_run_id: 'wrun_1',
  task_status: 'ready_for_acceptance',
  result_status: 'succeeded',
  trigger: 'snapshot',
  version: 1,
  summary: "Workflow 'Authorization audit' completed with result succeeded.",
  sections: [],
  files: [
    {
      label: 'result',
      kind: 'task_summary',
      role: 'output',
      source: 'workflow_output',
      artifact_id: 'art_out1',
      path: null,
      mime: null,
      byte_size: 128,
      availability: 'available',
      inherited: false,
      node_id: 'nrun_1',
      output_slot: 'result',
      note: null,
    },
    {
      label: 'src/app.py',
      kind: 'changed_path',
      role: 'changed',
      source: 'task_evidence',
      artifact_id: null,
      path: 'src/app.py',
      mime: null,
      byte_size: null,
      availability: 'missing',
      inherited: false,
      node_id: null,
      output_slot: null,
      note: '结果只记录了变更路径。',
    },
  ],
  body: { kind: 'text', text: 'final answer', truncated: false, content_complete: true },
  body_ref: { record_id: 'rec_1', sha256: 'a'.repeat(64), content_complete: true },
  notes: [],
  truncated: false,
}

function item(result: TaskResultWire | undefined): TimelineItem {
  return {
    item_id: 'result:ses_root:task_1:out_1',
    kind: 'result',
    workspace_id: 'ws_1',
    session_id: 'ses_root',
    order_key: [1, 0, 0, 'result:ses_root:task_1:out_1'],
    revision: 1,
    source: { origin_session_id: 'ses_root', source_kind: 'task_outcome', source_id: 'out_1', task_run_id: 'task_1' },
    content: null,
    content_ref: null,
    ...(result === undefined ? {} : { result }),
  }
}

function jsonResponse(value: unknown) {
  return new Response(JSON.stringify(value), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  })
}

describe('TaskResultMessage', () => {
  let container: HTMLDivElement
  let root: Root
  let calls: string[]
  let client: ApiClient
  let onOpenFile: ReturnType<typeof vi.fn<(target: FileTarget) => void>>

  beforeEach(() => {
    calls = []
    client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async url => {
        const path = String(url)
        calls.push(path)
        if (path.includes('/content/')) return jsonResponse({ content: 'the full answer body', attachments: [] })
        return jsonResponse({})
      },
    })
    onOpenFile = vi.fn<(target: FileTarget) => void>()
    container = document.createElement("div")
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
  })

  it('renders the real answer and opens declared outputs and changed paths differently', async () => {
    await act(async () => {
      root.render(
        <TaskResultMessage item={item(RESULT)} client={client} onOpenFile={onOpenFile} onTask={() => {}} />,
      )
    })
    expect(container.textContent).toContain('final answer')
    expect(container.textContent).toContain('执行完成，等待验收')
    expect(container.textContent).not.toContain("completed with result succeeded")

    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'result' }))
    expect(onOpenFile).toHaveBeenCalledWith({
      kind: 'artifact',
      artifactId: 'art_out1',
      label: 'result',
      path: null,
      taskRunId: 'task_1',
    })
    await user.click(screen.getByRole('button', { name: 'src/app.py' }))
    expect(onOpenFile).toHaveBeenCalledWith({ kind: 'workspace', path: 'src/app.py' })
  })

  it('opens a registered delivery by its real name and shows its type', async () => {
    const delivery: TaskResultWire = {
      ...RESULT,
      files: [
        {
          label: '页面',
          kind: 'deliverable',
          role: 'delivery',
          source: 'workflow_delivery',
          artifact_id: 'art_file1',
          path: 'cyber-town.html',
          name: 'cyber-town.html',
          mime: 'text/html',
          byte_size: 4096,
          availability: 'available',
          inherited: false,
          node_id: 'nrun_1',
          output_slot: 'result',
          resource_count: 2,
          note: null,
        },
      ],
    }
    await act(async () => {
      root.render(<TaskResultMessage item={item(delivery)} client={client} onOpenFile={onOpenFile} onTask={() => {}} />)
    })
    expect(container.textContent).toContain('交付文件')
    expect(container.textContent).toContain('text/html')
    expect(container.textContent).toContain('2 个依赖')
    await userEvent.setup().click(screen.getByRole('button', { name: '页面' }))
    expect(onOpenFile).toHaveBeenCalledWith({
      kind: 'artifact',
      artifactId: 'art_file1',
      label: '页面',
      path: 'cyber-town.html',
      taskRunId: 'task_1',
    })
  })

  it('does not fetch an already complete result', async () => {
    await act(async () => root.render(<TaskResultMessage item={item(RESULT)} client={client} onTask={() => {}}/>))
    expect(screen.queryByRole('button', {name:'查看完整结果'})).toBeNull()
  })

  it('can fetch the full result without an excerpt', async () => {
    await act(async () => {
      root.render(<TaskResultMessage item={item({...RESULT, body:null})} client={client} onOpenFile={onOpenFile} onTask={() => {}} />)
    })
    expect(calls.filter(path => path.includes('/content/'))).toEqual([])
    await userEvent.setup().click(screen.getByRole('button', { name: '查看完整结果' }))
    await act(async () => { await Promise.resolve() })
    expect(calls).toContain('/v1/workspaces/ws_1/sessions/ses_root/content/rec_1')
    expect(container.textContent).toContain('the full answer body')
  })

  it('updates the expanded result heading and can return to the excerpt', async () => {
    const excerpt: TaskResultWire = {...RESULT, body:{...RESULT.body!, content_complete:false}}
    await act(async () => root.render(<TaskResultMessage item={item(excerpt)} client={client} onTask={() => {}}/>))
    expect(screen.getByText('结果正文（摘录）')).toBeTruthy()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', {name:'查看完整结果'}))
    expect(screen.getByText('完整结果正文')).toBeTruthy()
    await user.click(screen.getByRole('button', {name:'收起完整结果'}))
    expect(screen.getByText('结果正文（摘录）')).toBeTruthy()
    expect(screen.getByText('final answer')).toBeTruthy()
    await user.click(screen.getByRole('button', {name:'查看完整结果'}))
    expect(calls.filter(path => path.includes('/content/'))).toHaveLength(1)
  })

  it('renders structured sections when the contract has no text body', async () => {
    const structured: TaskResultWire = {
      ...RESULT,
      body: null,
      body_ref: null,
      sections: [{ label: '综合结论', kind: 'text', items: ['授权测试覆盖不足'] }],
    }
    await act(async () => {
      root.render(<TaskResultMessage item={item(structured)} client={client} onOpenFile={onOpenFile} onTask={() => {}} />)
    })
    expect(container.textContent).not.toContain("completed with result succeeded.")
    expect(container.textContent).toContain("执行完成，等待验收")
    expect(container.textContent).toContain('综合结论')
    expect(container.textContent).toContain('授权测试覆盖不足')
  })

  it('reports missing result data without inventing a projection', async () => {
    const onTask = vi.fn<(id: string) => void>()
    await act(async () => {
      root.render(<TaskResultMessage item={item(undefined)} client={client} onOpenFile={onOpenFile} onTask={onTask} />)
    })
    expect(screen.getByRole('alert').textContent).toContain('任务结果数据缺失')
    expect(onTask).not.toHaveBeenCalled()
  })

  it('never reports a failed or cancelled task as a success', () => {
    expect(resultStatusLabel({ ...RESULT, task_status: 'failed' })).toBe('未成功 · 失败')
    expect(resultStatusLabel({ ...RESULT, task_status: 'cancelled' })).toBe('未成功 · 已取消')
    expect(resultStatusLabel({ ...RESULT, result_status: 'needs_revision' })).toBe('需要修改')
  })

  it('omits empty change button for ordinary Q&A, prioritizes change entry for file tasks, and marks workspace file links as current files', async () => {
    const onChanges = vi.fn<(id: string, label?: string) => void>()
    const onDecide = vi.fn<(kind: 'accept' | 'resume') => void>()
    const qaResult: TaskResultWire = {
      ...RESULT,
      files: [],
      body: { kind: 'text', text: '普通回答，见 [a.py](a.py)。', truncated: false, content_complete: true },
    }
    await act(async () => {
      root.render(
        <TaskResultMessage
          item={item(qaResult)}
          client={client}
          onOpenFile={onOpenFile}
          onTask={() => {}}
          onChanges={onChanges}
          onDecide={onDecide}
          changeCount={0}
        />,
      )
    })
    expect(screen.queryByRole('button', { name: /查看变更|查看 .* 个文件的改动|查看代码变更/ })).toBeNull()
    expect(screen.getByRole('button', { name: '接受结果' }).className).toContain('approval-primary-action')
    const inlineFileLink = screen.getByRole('button', { name: /a\.py.*当前工作区文件/ })
    expect(inlineFileLink.textContent).toBe('a.py')
    expect(inlineFileLink.getAttribute('title')).toContain('查看当前文件')
    expect(container.textContent).not.toContain('（查看当前文件）')

    await act(async () => {
      root.render(
        <TaskResultMessage
          item={item({ ...RESULT, files: [] })}
          client={client}
          onOpenFile={onOpenFile}
          onTask={() => {}}
          onChanges={onChanges}
          onDecide={onDecide}
          changeCount={null}
        />,
      )
    })
    const fallbackChangeBtn = screen.getByRole('button', { name: '查看代码变更' })
    expect(fallbackChangeBtn.className).not.toContain('approval-primary-action')
    expect(screen.getByRole('button', { name: '接受结果' }).className).toContain('approval-primary-action')
    await userEvent.setup().click(fallbackChangeBtn)
    expect(onChanges).toHaveBeenCalledWith('task_1', undefined)

    await act(async () => {
      root.render(
        <TaskResultMessage
          item={item(RESULT)}
          client={client}
          onOpenFile={onOpenFile}
          onTask={() => {}}
          onChanges={onChanges}
          onDecide={onDecide}
        />,
      )
    })
    const changeBtn = screen.getByRole('button', { name: '查看 1 个文件的改动' })
    expect(changeBtn.className).toContain('approval-primary-action')
    expect(screen.getByRole('button', { name: '接受结果' }).className).not.toContain('approval-primary-action')
    expect(container.textContent).toContain('查看当前文件 · 相关变更')

    await userEvent.setup().click(changeBtn)
    expect(onChanges).toHaveBeenCalledWith('task_1', undefined)
    expect(onDecide).not.toHaveBeenCalled()
  })

  it('keeps the change entry in SessionChat when change counts fail to load for result and workflow card', async () => {
    class StubSocket {
      onopen?: () => void
      onmessage?: (e: { data: string }) => void
      constructor() { queueMicrotask(() => this.onopen?.()) }
      send() {}
      close() {}
    }
    vi.stubGlobal('WebSocket', StubSocket)
    try {
      const task = {
        task_run_id: 'task_fail_cnt',
        session_id: 'ses_root',
        purpose: 'user' as const,
        status: 'ready_for_acceptance' as const,
        attempt: 1,
        row_version: 1,
        created_at: '2026-12-13T10:00:00Z',
        updated_at: '2026-12-13T10:01:00Z',
        accepted_at: null,
        closed_at: null,
      }
      const wfTask = { ...task, task_run_id: 'task_wf_fail_cnt' }
      const noFileResult: TaskResultWire = { ...RESULT, task_run_id: task.task_run_id, workflow_run_id: null, files: [] }
      const card: WorkflowCardView = {
        client_message_id: 'msg_wf_fail',
        position: 1,
        text: '构建检查',
        status: 'settled',
        workflow_run_id: 'wrun_fail',
        task_run_id: wfTask.task_run_id,
        run_status: 'completed',
        outcome: { summary: 'completed', task_status: 'ready_for_acceptance' },
        workflow: { workflow_definition_id: 'build', workflow_revision_id: 'wrev_1' },
      }
      const chatClient = new ApiClient({
        baseUrl: '',
        token: '',
        fetchImpl: async url => {
          const path = String(url)
          if (path.includes('/capabilities')) {
            return jsonResponse({
              interaction_protocol_version: 1,
              workspace_id: 'ws_1',
              features: { chat: { available: true }, attachments: { available: true } },
              attachment_limits: { file_bytes: 1024, message_files: 1, text_chars: 1000, pdf_pages: 1, media_types: [] },
              limits: { text_chars: 4096 },
              execution_ready: true,
            } satisfies ChatCapabilities)
          }
          if (path.includes('/settings')) {
            const doc = { settings: { model: { provider_id: 'p', model_id: 'm' }, generation: null, permission: 'manual' }, revision: 1 }
            return jsonResponse({ effective: doc.settings, sources: {}, documents: { session: doc, workspace: doc, global: doc }, permission_presets: [] })
          }
          if (path.endsWith('/providers')) return jsonResponse({ revision: 1, active_model: null, adapters: [], presets: [], providers: [] })
          if (path.includes('/workflow-interactions')) return jsonResponse({ items: [card], next_cursor: null })
          if (path.includes('/changes')) return new Response(JSON.stringify({ error: { message: 'unavailable' } }), { status: 503 })
          if (path.includes('/snapshot')) {
            return jsonResponse({
              stream_epoch: 'ep_1',
              sequence: 0,
              timeline: { items: [{ ...item(noFileResult), source: { task_run_id: task.task_run_id } }], has_more: false, next_cursor: null, bytes: 0 },
              queue: { paused: false, active_agent_run_id: null, revision: 1, items: [] },
              draft: null,
              event_cursor: 0,
              session: { session_id: 'ses_root', lifecycle: 'active', health: 'ok', created_at: '', updated_at: '', current_task_run_id: task.task_run_id, parent_session_id: null },
              acceptance_tasks: [
                { task, summary: null, workflow_run_id: null },
                { task: wfTask, summary: null, workflow_run_id: 'wrun_fail' },
              ],
            } satisfies ChatSnapshot)
          }
          return jsonResponse({})
        },
      })
      const inspector = new InspectorStore()
      await act(async () => {
        root.render(
          <SessionChat
            client={chatClient}
            store={new SyncStore({ client: chatClient, token: '' })}
            capabilities={{
              interaction_protocol_version: 1,
              workspace_id: 'ws_1',
              features: { chat: { available: true }, attachments: { available: true } },
              attachment_limits: { file_bytes: 1024, message_files: 1, text_chars: 1000, pdf_pages: 1, media_types: [] },
              limits: { text_chars: 4096 },
              execution_ready: true,
            }}
            sessionId="ses_root"
            drafts={new DraftStorage(sessionStorage)}
            planStore={new TaskPlanStore(chatClient, 'ws_1', 'ses_root')}
            planHandoff={{ current: null }}
            inspector={inspector}
            fileBuffers={new FileBufferStore(chatClient)}
            onSessionUpserted={() => {}}
            onFork={() => {}}
            onSelectSession={() => {}}
            onNew={async () => {}}
            onSettings={() => {}}
            onWorkflowEdit={() => {}}
            onNavigate={() => {}}
          />,
        )
      })
      const buttons = await screen.findAllByRole('button', { name: '查看代码变更' })
      expect(buttons).toHaveLength(2)
      await userEvent.setup().click(buttons[0])
      expect(inspector.getState().activeTab).toBe('changes')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('restores keyboard focus at 320px from 查看 1 个文件的改动 via Shift+Tab -> 返回对话 -> Enter, falls back to input when button disappears, keeps toggle return, and guards desktop/session/background', async () => {
    let socket: StubSocket | undefined
    class StubSocket {
      onopen?: () => void
      onmessage?: (e: { data: string }) => void
      constructor() {
        socket = this
        queueMicrotask(() => this.onopen?.())
      }
      send() {
        this.onmessage?.({
          data: JSON.stringify({
            workspace_id: 'ws_1',
            session_id: 'ses_kbd',
            type: 'hello',
            stream_epoch: 'ep_kbd',
            sequence: 0,
          }),
        })
      }
      close() {}
    }
    let measure: ResizeObserverCallback | undefined
    vi.stubGlobal('WebSocket', StubSocket)
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: ResizeObserverCallback) { measure = cb }
      observe() {}
      disconnect() {}
    })
    try {
      const user = userEvent.setup()
      const task = {
        task_run_id: 'task_kbd',
        session_id: 'ses_kbd',
        purpose: 'user' as const,
        status: 'ready_for_acceptance' as const,
        attempt: 1,
        row_version: 1,
        created_at: '2026-12-14T10:00:00Z',
        updated_at: '2026-12-14T10:01:00Z',
        accepted_at: null,
        closed_at: null,
      }
      const changedResult: TaskResultWire = {
        ...RESULT,
        task_run_id: task.task_run_id,
        workflow_run_id: null,
        files: [RESULT.files[1]],
      }
      const manifest = { exists: true, sha256: 'a'.repeat(64), byte_size: 4, mode: 420, snapshot_id: 'art_1' }
      const changeRow = {
        change_id: 'chg_kbd',
        task_run_id: task.task_run_id,
        tool_execution_id: 'tex_kbd',
        workspace_sequence: 1,
        path: 'src/app.py',
        operation: 'replace',
        origin: 'tool',
        related_change_ids: [],
        before: manifest,
        after: { ...manifest, sha256: 'b'.repeat(64) },
        effect_state: 'applied',
        coverage: 'complete',
        omission_reason: null,
        review_state: 'unreviewed',
        row_version: 1,
        restore_support: 'ready',
        restore_reason: null,
      }
      let currentSnapshotItems: TimelineItem[] = [
        { ...item(changedResult), session_id: 'ses_kbd', source: { task_run_id: task.task_run_id } },
      ]
      let currentAcceptance = [{ task, summary: null, workflow_run_id: null }]
      let currentChanges = [changeRow]
      const chatClient = new ApiClient({
        baseUrl: '',
        token: '',
        fetchImpl: async url => {
          const path = String(url)
          if (path.includes('/capabilities')) {
            return jsonResponse({
              interaction_protocol_version: 1,
              workspace_id: 'ws_1',
              features: { chat: { available: true }, attachments: { available: true } },
              attachment_limits: { file_bytes: 1024, message_files: 1, text_chars: 1000, pdf_pages: 1, media_types: [] },
              limits: { text_chars: 4096 },
              execution_ready: true,
            } satisfies ChatCapabilities)
          }
          if (path.includes('/settings')) {
            const doc = { settings: { model: { provider_id: 'p', model_id: 'm' }, generation: null, permission: 'manual' }, revision: 1 }
            return jsonResponse({
              effective: doc.settings,
              sources: {},
              documents: { session: doc, workspace: doc, global: doc },
              permission_presets: [{ preset: 'manual', label: '手动', available: true }],
            })
          }
          if (path.endsWith('/providers')) {
            return jsonResponse({ revision: 1, active_model: null, adapters: [], presets: [], providers: [{ provider_id: 'p', credential_status: 'unchecked', models: [{ model_id: 'm' }] }] })
          }
          if (path.includes('/workflow-interactions')) return jsonResponse({ items: [], next_cursor: null })
          if (path.includes('/changes/chg_kbd/diff')) {
            return jsonResponse({
              change: changeRow,
              before: changeRow.before,
              after: changeRow.after,
              diff: '--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-old\n+new',
              next_offset: null,
              complete: true,
              restore_support: 'ready',
            })
          }
          if (path.includes('/changes')) {
            return jsonResponse({ items: currentChanges, next_cursor: null, view_digest: 'vd_1', uncovered_commands: 0, coverage_message: '', empty_message: null })
          }
          if (path.includes('/tasks/')) return jsonResponse({ task })
          if (path.includes('/snapshot')) {
            return jsonResponse({
              stream_epoch: 'ep_kbd',
              sequence: 0,
              timeline: { items: currentSnapshotItems, has_more: false, next_cursor: null, bytes: 0 },
              queue: { paused: false, active_agent_run_id: null, revision: 1, items: [] },
              draft: null,
              event_cursor: 0,
              session: { session_id: 'ses_kbd', lifecycle: 'active', health: 'ok', created_at: '', updated_at: '', current_task_run_id: task.task_run_id, parent_session_id: null },
              acceptance_tasks: currentAcceptance,
            } satisfies ChatSnapshot)
          }
          return jsonResponse({})
        },
      })
      const inspector = new InspectorStore()
      const syncStore = new SyncStore({ client: chatClient, token: '' })
      const planStore = new TaskPlanStore(chatClient, 'ws_1', 'ses_kbd')
      const drafts = new DraftStorage(sessionStorage)
      const fileBuffers = new FileBufferStore(chatClient)
      const renderSession = (sessionId = 'ses_kbd', foreground = true) => {
        root.render(
          <SessionChat
            client={chatClient}
            store={syncStore}
            capabilities={{
              interaction_protocol_version: 1,
              workspace_id: 'ws_1',
              features: { chat: { available: true }, attachments: { available: true } },
              attachment_limits: { file_bytes: 1024, message_files: 1, text_chars: 1000, pdf_pages: 1, media_types: [] },
              limits: { text_chars: 4096 },
              execution_ready: true,
            }}
            sessionId={sessionId}
            foreground={foreground}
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
      }
      await act(async () => { renderSession() })

      const workspaceEl = container.querySelector('.chat-session-workspace') as HTMLElement
      let viewportWidth = 320
      Object.defineProperty(workspaceEl, 'clientWidth', { configurable: true, get: () => viewportWidth })

      // 1. Open from result card "查看 1 个文件的改动" via Enter -> Shift+Tab -> ← 返回对话 -> Enter -> returns to result button
      const resultBtn = await screen.findByRole('button', { name: '查看 1 个文件的改动' })
      resultBtn.focus()
      expect(document.activeElement).toBe(resultBtn)
      await user.keyboard('{Enter}')
      act(() => measure?.([], {} as ResizeObserver))
      expect(inspector.getState().visible).toBe(true)
      expect(inspector.getState().activeTab).toBe('changes')
      expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))

      await user.keyboard('{Shift>}{Tab}{/Shift}')
      const backBtn = screen.getByRole('button', { name: '← 返回对话' })
      expect(document.activeElement).toBe(backBtn)

      await user.keyboard('{Enter}')
      expect(inspector.getState().visible).toBe(false)
      expect(document.activeElement).toBe(resultBtn)

      // 2. Open from panel toggle "显示执行面板" via Enter -> Shift+Tab -> ← 返回对话 -> Enter -> returns to toggle
      const toggleBtn = screen.getByRole('button', { name: '显示执行面板' })
      toggleBtn.focus()
      await user.keyboard('{Enter}')
      act(() => measure?.([], {} as ResizeObserver))
      expect(inspector.getState().visible).toBe(true)
      expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))
      await user.keyboard('{Shift>}{Tab}{/Shift}')
      expect(document.activeElement).toBe(screen.getByRole('button', { name: '← 返回对话' }))
      await user.keyboard('{Enter}')
      expect(inspector.getState().visible).toBe(false)
      expect(document.activeElement).toBe(toggleBtn)

      // 3. Open from result card, then snapshot updates so original button disappears -> falls back to session message input
      resultBtn.focus()
      await user.keyboard('{Enter}')
      act(() => measure?.([], {} as ResizeObserver))
      expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))
      currentSnapshotItems = [
        {
          ...item({
            ...changedResult,
            task_run_id: 'task_kbd_2',
            task_status: 'accepted',
            files: [],
          }),
          revision: 2,
          session_id: 'ses_kbd',
          source: { task_run_id: 'task_kbd_2' },
        },
      ]
      currentAcceptance = []
      currentChanges = []
      await act(async () => {
        socket?.onmessage?.({
          data: JSON.stringify({
            workspace_id: 'ws_1',
            session_id: 'ses_kbd',
            type: 'queue_changed',
            stream_epoch: 'ep_kbd',
            sequence: 1,
            payload: {},
          }),
        })
      })
      await waitFor(() => expect(resultBtn.isConnected).toBe(false))
      await user.keyboard('{Shift>}{Tab}{/Shift}')
      expect(document.activeElement).toBe(screen.getByRole('button', { name: '← 返回对话' }))
      await user.keyboard('{Enter}')
      expect(inspector.getState().visible).toBe(false)
      expect(document.activeElement).toBe(screen.getByLabelText('消息输入'))

      // 4. Desktop (1200px): when focus is in composer input, closing panel must NOT hijack focus
      viewportWidth = 1200
      act(() => measure?.([], {} as ResizeObserver))
      const composer = screen.getByLabelText('消息输入')
      await user.click(screen.getByRole('button', { name: '显示执行面板' }))
      act(() => measure?.([], {} as ResizeObserver))
      expect(inspector.getState().visible).toBe(true)
      composer.focus()
      expect(document.activeElement).toBe(composer)
      act(() => inspector.setVisible(false))
      expect(document.activeElement).toBe(composer)

      // 5. Already closed + backgrounded + session switch must NOT hijack focus
      act(() => inspector.setVisible(false))
      expect(document.activeElement).toBe(composer)
      await act(async () => { renderSession('ses_kbd', false) })
      expect(document.activeElement).toBe(composer)
      await act(async () => { renderSession('ses_other', true) })
      expect(document.activeElement).not.toBe(screen.queryByRole('tab'))
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
