// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../../api/client'
import type { WorkflowRunWire } from '../../api/types'
import { InspectorStore, type InspectorScope } from '../../state/inspector'
import { NavigationStore } from '../../state/navigation'
import { WORKFLOW_EDITOR_FIXTURE } from '../../test/fixtures/workflowEditor'
import { SyncStore } from '../../state/sync'
import { TaskPlanStore } from '../../state/taskPlan'
import { ChatColumns } from './ChatColumns'

const scope: InspectorScope = { workspaceId: 'ws_1', sessionId: 'se_1' }

class MockResizeObserver {
  static instances: MockResizeObserver[] = []
  private readonly callback: ResizeObserverCallback
  constructor(callback: ResizeObserverCallback) {
    this.callback = callback
    MockResizeObserver.instances.push(this)
  }
  observe() {}
  unobserve() {}
  disconnect() {}
  trigger() {
    this.callback([], this as unknown as ResizeObserver)
  }
}

function setWidth(element: Element, width: number) {
  Object.defineProperty(element, 'clientWidth', { configurable: true, value: width })
  act(() => {
    for (const observer of [...MockResizeObserver.instances]) observer.trigger()
  })
}

function Harness({ store }: { store: InspectorStore }) {
  return (
    <section className="chat-session-workspace">
      <ChatColumns store={store} center={() => <input aria-label="草稿" defaultValue="未发送的草稿" />} />
    </section>
  )
}

describe('ChatColumns compact mode', () => {
  let container: HTMLDivElement
  let root: Root
  let store: InspectorStore
  const originalRO = globalThis.ResizeObserver
  const originalDOMMatrixReadOnly = globalThis.DOMMatrixReadOnly

  beforeEach(() => {
    sessionStorage.clear()
    MockResizeObserver.instances = []
    ;(globalThis as { ResizeObserver?: unknown }).ResizeObserver = MockResizeObserver
    if (typeof globalThis.DOMMatrixReadOnly !== 'function') {
      ;(globalThis as { DOMMatrixReadOnly?: unknown }).DOMMatrixReadOnly = class DOMMatrixReadOnlyStub {
        m22 = 1
        m41 = 0
        m42 = 0
      }
    }
    store = new InspectorStore()
    store.setScope(scope)
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
    act(() => {
      root.render(<Harness store={store} />)
    })
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    ;(globalThis as { ResizeObserver?: unknown }).ResizeObserver = originalRO
    ;(globalThis as { DOMMatrixReadOnly?: unknown }).DOMMatrixReadOnly = originalDOMMatrixReadOnly
  })

  const section = () => container.querySelector('section') as HTMLElement
  const center = () => container.querySelector('.chat-center') as HTMLElement
  const aside = () => container.querySelector('aside') as HTMLElement

  it('protects unsaved plan edits during navigation and returns from a historical draft', async () => {
    const fixture = WORKFLOW_EDITOR_FIXTURE.drafts.normal
    const draft = {...fixture, draft: {...fixture.draft, diagnostics: [{
      node_id: 'research', code: 'implementation_requires_write_access', severity: 'error', message: '需要写入授权',
    }]}}
    const writeRequests: unknown[] = []
    const client = new ApiClient({
      baseUrl: '', token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        if (url.includes('/task-plan/drafts/')) return Response.json({draft, version: null})
        if (url.endsWith('/task-plan/edit')) {
          writeRequests.push(JSON.parse(String(init?.body)))
          return Response.json({status: 'succeeded'})
        }
        if (url.includes('/task-plan')) return Response.json({
          draft, version: null, run: {workflow_run_id: 'wrun_latest', status: 'completed', result_status: 'succeeded', active_node_ids: [], nodes: []},
          candidate: null, generation: null, operations: [],
          binding: {mode: 'initial', planning_binding_id: 'wplan_second', status: 'active'},
          plan: null, ownership: null, allowed_actions: [], control: {state: 'draft'},
          execution: {allowed: false, binding_started: false, blockers: []},
        })
        return Response.json({workflow_runs: [], next_cursor: null})
      },
    })
    const navigation = new NavigationStore('#/chat')
    const planStore = new TaskPlanStore(client, scope.workspaceId, scope.sessionId)
    const syncStore = new SyncStore({client, token: ''})
    await planStore.refresh()
    act(() => {
      store.openInspectorTab('workflow', {})
      root.render(<section className="chat-session-workspace">
        <ChatColumns store={store} bodyProps={{
          client, planStore, syncStore, connection: 'live',
          registerGuard: navigation.registerDirtyGuard,
        }} center={() => <div>对话</div>}/>
      </section>)
    })
    setWidth(section(), 1100)
    fireEvent.click(await screen.findByTestId('rf__node-research'))
    const task = await screen.findByLabelText<HTMLTextAreaElement>('节点任务 research')
    expect(task.disabled).toBe(false)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', {name: '为此步骤授权写入'}))
    await user.click(screen.getByRole('button', {name: '确认写入权限'}))
    await waitFor(() => expect(writeRequests).toEqual([expect.objectContaining({
      binding_id: 'wplan_second', confirm_write_access: true, expected_version: draft.draft.row_version,
    })]))
    await waitFor(() => expect(task.disabled).toBe(false))
    fireEvent.change(task, {target: {value: '新任务描述'}})
    expect(navigation.hasDirtyGuards()).toBe(true)

    let leave!: Promise<boolean>
    act(() => { leave = navigation.navigate({kind: 'editor', target: 'workflows'}) })
    fireEvent.click(await screen.findByRole('button', {name: '留在此页'}))
    await expect(leave).resolves.toBe(false)

    // Session selection uses confirmLeave() before switching the owning store.
    act(() => { leave = navigation.confirmLeave() })
    fireEvent.click(await screen.findByRole('button', {name: '放弃修改'}))
    await expect(leave).resolves.toBe(true)
    expect(navigation.hasDirtyGuards()).toBe(false)

    act(() => store.openInspectorTab('workflow', {workflowDraftId: 'wdraft_history'}))
    fireEvent.click(await screen.findByRole('button', {name: '返回当前计划'}))
    expect(store.getState().targets.workflow?.workflowDraftId).toBeUndefined()
    expect(await screen.findByTestId('plan-review-workspace')).toBeTruthy()

    act(() => store.openInspectorTab('workflow', {workflowRunId: 'wrun_1'}))
    expect(screen.getAllByRole('button', {name: /查看当前(计划|草稿)/})).toHaveLength(1)
    expect(screen.queryByTestId('plan-review-workspace')).toBeNull()
    fireEvent.click(screen.getByRole('button', {name: '查看当前计划'}))
    expect(store.getState().targets.workflow?.workflowRunId).toBeUndefined()
    expect(await screen.findByTestId('plan-review-workspace')).toBeTruthy()
  })

  it.each([
    ['failed', 'repair', '生成修复计划'],
    ['draining', 'change', '修改后续计划'],
    ['running', 'change', '修改后续计划'],
  ])('opens an editable draft for a %s run even when run details are unavailable', async (status, mode, label) => {
    let run = {workflow_run_id: 'wrun_current', status, row_version: 3, nodes: [], active_node_ids: []}
    let prepared = false
    const preparationRequests: unknown[] = []
    const client = new ApiClient({
      baseUrl: '', token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        if (url.endsWith(`/task-plan/${mode}`)) {
          preparationRequests.push(JSON.parse(String(init?.body)))
          prepared = true
          return Response.json({})
        }
        if (url.includes('/task-plan?')) return Response.json({
          run, draft: prepared ? WORKFLOW_EDITOR_FIXTURE.drafts.normal : null,
          binding: {mode: prepared ? mode : 'initial', status: 'active', parent_run_id: run.workflow_run_id},
          allowed_actions: [mode], control: {state: run.status === 'failed' ? 'terminal' : run.status},
          execution: {allowed: prepared, blockers: []}, candidate: null, generation: null, operations: [],
        })
        if (url.includes('/workflow-runs?')) return Response.json({workflow_runs: [], next_cursor: null})
        return Response.json({}, {status: 503})
      },
    })
    const planStore = new TaskPlanStore(client, scope.workspaceId, scope.sessionId)
    const syncStore = new SyncStore({client, token: ''})
    await planStore.refresh()
    act(() => {
      store.openInspectorTab('workflow', {workflowRunId: run.workflow_run_id})
      root.render(<section className="chat-session-workspace">
        <ChatColumns store={store} bodyProps={{
          client, planStore, syncStore, connection: 'live', onWorkflowEdit: () => {},
        }} center={() => <div>对话</div>}/>
      </section>)
    })
    setWidth(section(), 1100)
    await userEvent.setup().click(await screen.findByRole('button', {name: label}))
    expect(await screen.findByTestId('plan-review-workspace')).toBeTruthy()
    expect(preparationRequests).toEqual([expect.objectContaining({
      workflow_run_id: 'wrun_current', expected_row_version: 3,
    })])
    expect(store.getState().targets.workflow?.workflowRunId).toBeUndefined()
    fireEvent.click(await screen.findByTestId('rf__node-research'))
    const task = screen.getByLabelText<HTMLTextAreaElement>('节点任务 research')
    expect(task.disabled).toBe(false)
    if (mode === 'change') {
      fireEvent.change(task, {target: {value: '保留尚未保存的修改'}})
      run = {...run, status: 'paused', row_version: 4}
      await act(async () => planStore.refresh(undefined, true))
      expect(screen.getByLabelText<HTMLTextAreaElement>('节点任务 research').value).toBe('保留尚未保存的修改')
    }
  })

  it('keeps side-by-side layout at and above the 480+400+divider threshold', () => {
    act(() => store.openInspectorTab('context'))
    setWidth(section(), 881)
    expect(aside().dataset.layoutMode).toBe('regular')
    expect(center().hidden).toBe(false)
    setWidth(section(), 1440)
    expect(aside().dataset.layoutMode).toBe('regular')
  })

  it('replaces (not overlays) the chat body below the threshold, kept alive hidden/inert', () => {
    act(() => store.openInspectorTab('context'))
    setWidth(section(), 880)
    expect(aside().dataset.layoutMode).toBe('compact')
    // Replacement: the chat body leaves the layout but stays mounted.
    expect(center().hidden).toBe(true)
    expect(center().getAttribute('inert')).not.toBeNull()
    expect(screen.getByLabelText('草稿', { exact: true }).closest('.chat-center')).not.toBeNull()
    // No overlay element is introduced; the panel is a sibling, not a cover.
    expect(aside().parentElement).toBe(section())
    expect(document.fullscreenElement ?? null).toBeNull()
  })

  it('measures the current width only after the hidden inspector opens', () => {
    setWidth(section(), 500)
    expect(aside().hidden).toBe(true)
    expect(center().hidden).toBe(false)
    expect(MockResizeObserver.instances).toHaveLength(0)
    act(() => store.openInspectorTab('context'))
    expect(aside().dataset.layoutMode).toBe('compact')
    expect(center().hidden).toBe(true)
  })

  it('restores the chat body with its state via 返回对话', async () => {
    const user = userEvent.setup()
    act(() => store.openInspectorTab('context'))
    const draft = screen.getByLabelText('草稿') as HTMLInputElement
    await user.clear(draft)
    await user.type(draft, '改成新草稿')
    setWidth(section(), 700)
    expect(center().hidden).toBe(true)
    await user.click(screen.getByRole('button', { name: /返回对话/ }))
    expect(store.getState().visible).toBe(false)
    expect(center().hidden).toBe(false)
    expect(center().getAttribute('inert')).toBeNull()
    expect((screen.getByLabelText('草稿') as HTMLInputElement).value).toBe('改成新草稿')
    // Widening again keeps tabs and visibility state intact.
    setWidth(section(), 1440)
    expect(store.getState().tabs).toEqual(['context'])
  })

  it('clamps the expanded width instead of overflowing, without touching fullscreen', () => {
    act(() => {
      store.openInspectorTab('context')
      store.setSize('expanded')
    })
    setWidth(section(), 1000)
    expect(aside().dataset.layoutMode).toBe('regular')
    expect(aside().style.width).toBe('519px') // 1000 - 480 聊天 - 1 分隔线
    expect(document.fullscreenElement ?? null).toBeNull()
    setWidth(section(), 1440)
    expect(aside().style.width).toBe('620px')
  })

  it('renders divider resizer handle in regular mode and allows keyboard adjustments', async () => {
    const user = userEvent.setup()
    act(() => store.openInspectorTab('context'))
    setWidth(section(), 1200)

    const resizer = container.querySelector('.inspector-resizer') as HTMLElement
    expect(resizer).not.toBeNull()
    expect(resizer.getAttribute('role')).toBe('separator')
    expect(resizer.getAttribute('aria-orientation')).toBe('vertical')

    // Initial default width is 400px
    expect(aside().style.width).toBe('400px')

    // ArrowLeft widens the inspector by 10px
    resizer.focus()
    await user.keyboard('{ArrowLeft}')
    expect(store.getState().width).toBe(410)
    expect(aside().style.width).toBe('410px')

    // ArrowRight shrinks the inspector by 10px
    await user.keyboard('{ArrowRight}')
    expect(store.getState().width).toBe(400)
    expect(aside().style.width).toBe('400px')

    // Enter or double-click resets to 400px default
    await user.keyboard('{ArrowLeft}{ArrowLeft}')
    expect(store.getState().width).toBe(420)
    await user.keyboard('{Enter}')
    expect(store.getState().width).toBe(400)

    // Double click resets width
    act(() => store.setWidth(450))
    expect(aside().style.width).toBe('450px')
    await user.dblClick(resizer)
    expect(store.getState().width).toBe(400)
  })

  it('hides divider resizer in compact mode', () => {
    act(() => store.openInspectorTab('context'))
    setWidth(section(), 880) // compact
    expect(container.querySelector('.inspector-resizer')).toBeNull()
  })

  it('updates panel width via pointer dragging on resizer', () => {
    act(() => store.openInspectorTab('context'))
    setWidth(section(), 1200)

    const resizer = container.querySelector('.inspector-resizer') as HTMLElement
    expect(resizer).not.toBeNull()

    // Simulate pointerdown
    act(() => {
      resizer.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          button: 0,
          clientX: 800,
          pointerId: 1,
        }),
      )
    })

    // Drag left by 50px (clientX: 800 -> 750) => inspector widens by 50px
    act(() => {
      window.dispatchEvent(
        new PointerEvent('pointermove', {
          bubbles: true,
          clientX: 750,
          pointerId: 1,
        }),
      )
    })
    expect(store.getState().width).toBe(450)
    expect(aside().style.width).toBe('450px')

    // Release pointer
    act(() => {
      window.dispatchEvent(
        new PointerEvent('pointerup', {
          bubbles: true,
          clientX: 750,
          pointerId: 1,
        }),
      )
    })
    expect(store.getState().width).toBe(450)
  })

  it('shows live run controls in compact panel while hidden chat is inert, and keeps one group side-by-side', async () => {
    const user = userEvent.setup()
    const mutations: Array<{ url: string; body: Record<string, unknown> }> = []
    let runWire: WorkflowRunWire = {
      workflow_run_id: 'wrun_live',
      workflow_revision_id: 'wrev_live',
      root_task_run_id: 'task_live',
      status: 'running',
      row_version: 3,
      started_at: '2026-12-04T00:00:00Z',
      completed_at: null,
      budget_snapshot: {
        max_agent_generation_requests: 10,
        default_node_max_agent_generation_requests: 3,
        admission_timeout_seconds: null,
        max_concurrency: 1,
      },
      admission_deadline_at: null,
      input_artifacts: [],
      result_status: null,
      pending_terminal_intent: null,
      pause_requested: false,
      run_relation: 'initial',
      lineage_budget_root_run_id: 'wrun_live',
      parent_run_id: null,
      superseded_reason: null,
      allowed_actions: ['pause', 'cancel'],
      unavailable_actions: { resume: '仅已暂停的运行可恢复' },
    }
    let otherRun: WorkflowRunWire = {
      ...runWire,
      workflow_run_id: 'wrun_other',
      lineage_budget_root_run_id: 'wrun_other',
      started_at: '2026-12-03T23:59:00Z',
      status: 'paused',
      pause_requested: true,
      row_version: 5,
      allowed_actions: ['resume', 'cancel'],
    }
    const revision = {
      name: '窄屏控制验证',
      nodes: [
        {
          node_id: 'one',
          resolved_model_ref: { provider_id: 'fake-provider', model_id: 'm1' },
          task_contract: { objective: 'Perform one' },
          access_mode: 'read',
        },
      ],
      edges: [],
    }
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        const method = init?.method ?? 'GET'
        if (method === 'POST') {
          const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>
          mutations.push({ url, body })
          return Response.json({ result: { run: runWire } })
        }
        if (url.includes('/replans')) return Response.json({ proposals: [] })
        if (url.endsWith('/workflow-runs/wrun_live') || url.endsWith('/workflow-runs/wrun_other')) {
          return Response.json({
            view: {
              run: url.endsWith('/wrun_other') ? otherRun : runWire,
              revision,
              root_task: {
                task_run_id: 'task_live',
                workspace_id: 'ws_1',
                session_id: 'se_1',
                status: 'open',
                row_version: 1,
                purpose: 'workflow',
                created_at: '2026-12-04T00:00:00Z',
                updated_at: '2026-12-04T00:00:00Z',
              },
              nodes: [],
              effective_outputs: [],
              inherited_artifacts: [],
              agent_generation_request_count: 0,
              lineage_agent_generation_request_count: 0,
              pre_run_summary: {
                node_count: 1,
                models: ['fake-provider/m1'],
                max_concurrency: 1,
                max_agent_generation_requests: 10,
                writer_node_ids: [],
              },
              terminal_outcome: null,
            },
          })
        }
        if (url.includes('/workflow-runs?')) {
          return Response.json({ workflow_runs: [runWire, otherRun], next_cursor: null })
        }
        if (url.includes('/tasks/task_live')) {
          return Response.json({
            task: {
              task_run_id: 'task_live',
              workspace_id: 'ws_1',
              session_id: 'se_1',
              status: 'open',
              row_version: 1,
              purpose: 'workflow',
              created_at: '2026-12-04T00:00:00Z',
              updated_at: '2026-12-04T00:00:00Z',
            },
          })
        }
        if (url.includes('/task-plan')) {
          return Response.json({
            binding: null,
            draft: null,
            version: null,
            operations: [],
            generation: null,
            execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] },
            run: {
              workflow_run_id: runWire.workflow_run_id,
              status: runWire.status,
              result_status: null,
              pause_requested: runWire.pause_requested,
              row_version: runWire.row_version,
              lineage_root_run_id: runWire.workflow_run_id,
              origin: 'initial',
              active_node_ids: ['one'],
              nodes: [{ node_id: 'one', status: 'running' }],
            },
            candidate: null,
            ownership: { role: 'root', issues: [], workflow_run_id: null },
            plan: null,
            allowed_actions: [],
            control: {
              state: runWire.status,
              allowed_intents: [],
              hint: '',
              resume_available: runWire.status === 'paused',
              cancel_available: true,
              start_available: false,
              repair_available: false,
              target: {
                workflow_run_id: runWire.workflow_run_id,
                run_status: runWire.status,
                run_row_version: runWire.row_version,
                pause_requested: runWire.pause_requested,
                planning_operation_id: null,
                binding_id: null,
                binding_mode: null,
                draft_id: null,
                draft_version: null,
                execution_digest: null,
              },
              allowed_actions: [],
            },
          })
        }
        return Response.json({})
      },
    })
    const syncStore = new SyncStore({ client, token: '' })
    syncStore.rememberRunSummaries([runWire, otherRun])
    const planStore = new TaskPlanStore(client, 'ws_1', 'se_1')
    await planStore.refresh()

    const renderColumns = () => {
      root.render(
        <section className="chat-session-workspace">
          <ChatColumns
            store={store}
            bodyProps={{
              client,
              workspaceId: 'ws_1',
              sessionId: 'se_1',
              syncStore,
              planStore,
              connection: 'live',
              runs: [{ run: runWire, view: null, nodeEventSeq: 0 }, { run: otherRun, view: null, nodeEventSeq: 0 }],
              composerRunIds: new Set(['wrun_live', 'wrun_other']),
              showRun: false,
            }}
            center={() => (
              <div data-testid="composer-controls">
                <button type="button">
                  {runWire.status === 'paused' ? '继续执行' : '暂停工作流'}
                </button>
              </div>
            )}
          />
        </section>,
      )
    }

    act(() => {
      store.openInspectorTab('workflow')
      renderColumns()
    })
    // Wait for lazy PlanWorkflowInspector + WorkflowPanel mount.
    await waitFor(() => expect(within(aside()).getByText('窄屏控制验证')).toBeTruthy())

    // 1. Desktop side-by-side: chat is visible, so panel hides duplicate live controls (one group total).
    setWidth(section(), 1200)
    expect(aside().dataset.layoutMode).toBe('regular')
    expect(center().hidden).toBe(false)
    expect(within(center()).getByRole('button', { name: '暂停工作流' })).toBeTruthy()
    expect(within(aside()).queryByRole('button', { name: '暂停工作流' })).toBeNull()
    expect(within(aside()).queryByRole('button', { name: '停止并取消' })).toBeNull()

    // 2. Narrow running state (590px): chat is hidden/inert, panel renders pause + cancel with row_version=3.
    setWidth(section(), 590)
    expect(aside().dataset.layoutMode).toBe('compact')
    expect(center().hidden).toBe(true)
    const pauseButton = await within(aside()).findByRole('button', { name: '暂停工作流' })
    expect(within(aside()).getByRole('button', { name: '停止并取消' })).toBeTruthy()
    await user.click(pauseButton)
    await waitFor(() => expect(mutations).toHaveLength(1))
    expect(mutations[0]).toMatchObject({
      url: '/v1/workflow-runs/wrun_live/pause',
      body: { expected_row_version: 3 },
    })
    runWire = {
      ...runWire,
      status: 'draining',
      pause_requested: true,
      row_version: 4,
      allowed_actions: ['cancel'],
    }
    act(() => {
      syncStore.rememberRunSummaries([runWire])
      renderColumns()
    })
    expect(within(aside()).getByText('正在暂停…')).toBeTruthy()

    // 3. Narrow paused state: panel renders resume + cancel with row_version=5 and executes directly.
    runWire = {
      ...runWire,
      status: 'paused',
      pause_requested: true,
      row_version: 5,
      allowed_actions: ['resume', 'cancel'],
      unavailable_actions: { pause: '仅运行中或正在暂停时可请求暂停' },
    }
    syncStore.rememberRunSummaries([runWire])
    act(() => renderColumns())
    const resumeButton = await within(aside()).findByRole('button', { name: '继续执行' })
    expect(within(aside()).queryByText('正在暂停…')).toBeNull()
    await user.click(resumeButton)
    await waitFor(() => expect(mutations).toHaveLength(2))
    expect(mutations[1]).toMatchObject({
      url: '/v1/workflow-runs/wrun_live/resume',
      body: { expected_row_version: 5 },
    })
    const stop = () => within(aside()).getByRole('button', { name: '停止并取消' })
    const confirm = () => within(aside()).queryByRole('button', { name: '确认取消此运行？' })
    await user.click(stop())
    expect(confirm()).toBeTruthy()
    await user.click(within(aside()).getByRole('button', { name: /第 1 次运行/ }))
    expect(confirm()).toBeNull()
    await user.click(stop())
    expect(mutations).toHaveLength(2)
    expect(confirm()).toBeTruthy()

    otherRun = { ...otherRun, row_version: 6 }
    act(() => {
      syncStore.rememberRunSummaries([otherRun])
      renderColumns()
    })
    expect(confirm()).toBeNull()
    await user.click(stop())
    expect(mutations).toHaveLength(2)
    await user.click(within(aside()).getByRole('button', { name: '确认取消此运行？' }))
    await waitFor(() => expect(mutations).toHaveLength(3))
    expect(mutations[2]).toMatchObject({
      url: '/v1/workflow-runs/wrun_other/cancel',
      body: { expected_row_version: 6 },
    })
    otherRun = {
      ...otherRun,
      pending_terminal_intent: 'user_cancel',
      row_version: 7,
      allowed_actions: [],
    }
    act(() => {
      syncStore.rememberRunSummaries([otherRun])
      renderColumns()
    })
    expect(within(aside()).getByText('正在取消工作流…')).toBeTruthy()
    otherRun = { ...otherRun, status: 'cancelled', row_version: 8 }
    act(() => {
      syncStore.rememberRunSummaries([otherRun])
      renderColumns()
    })
    expect(within(aside()).queryByText('正在取消工作流…')).toBeNull()

    // 4. Desktop side-by-side again: panel hides live controls while composer shows the single primary group.
    await user.click(within(aside()).getByRole('button', { name: /第 2 次运行/ }))
    setWidth(section(), 1200)
    expect(aside().dataset.layoutMode).toBe('regular')
    expect(center().hidden).toBe(false)
    expect(within(center()).getByRole('button', { name: '继续执行' })).toBeTruthy()
    expect(within(aside()).queryByRole('button', { name: '继续执行' })).toBeNull()
    expect(within(aside()).queryByRole('button', { name: '停止并取消' })).toBeNull()
  })

  it('restores keyboard focus to trigger button or composer fallback in compact mode without hijacking desktop or toggle closes', async () => {
    const user = userEvent.setup()
    let showResultButton = true
    const toggleRef = { current: null as HTMLButtonElement | null }
    const inputRef = { current: null as HTMLTextAreaElement | null }
    const renderHarness = (sessionId = 'se_1', foreground = true) => {
      root.render(
        <section className="chat-session-workspace">
          <ChatColumns
            store={store}
            foreground={foreground}
            returnFocusRef={toggleRef}
            fallbackFocusRef={inputRef}
            bodyProps={{ workspaceId: 'ws_1', sessionId }}
            center={() => (
              <div>
                <button
                  ref={el => { toggleRef.current = el }}
                  type="button"
                  onClick={() => store.toggleVisible()}
                >
                  显示执行面板
                </button>
                {showResultButton && (
                  <button
                    type="button"
                    onClick={() => store.openInspectorTab('changes', { taskRunId: 'task_1' })}
                  >
                    查看 1 个文件的改动
                  </button>
                )}
                <textarea ref={el => { inputRef.current = el }} aria-label="消息输入" defaultValue="" />
              </div>
            )}
          />
        </section>,
      )
    }

    act(() => renderHarness())
    setWidth(section(), 320)

    // 1. Trigger button Enter -> Shift+Tab -> 返回对话 -> Enter -> returns to trigger button
    const triggerBtn = screen.getByRole('button', { name: '查看 1 个文件的改动' })
    triggerBtn.focus()
    await user.keyboard('{Enter}')
    setWidth(section(), 320)
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '← 返回对话' }))
    await user.keyboard('{Enter}')
    expect(store.getState().visible).toBe(false)
    expect(document.activeElement).toBe(triggerBtn)

    // 2. Toggle open -> Shift+Tab -> 返回对话 -> Enter -> returns to toggle button
    const toggleBtn = screen.getByRole('button', { name: '显示执行面板' })
    toggleBtn.focus()
    await user.keyboard('{Enter}')
    setWidth(section(), 320)
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(toggleBtn)

    // 3. Trigger button disappears while open -> falls back to composer input
    triggerBtn.focus()
    await user.keyboard('{Enter}')
    setWidth(section(), 320)
    showResultButton = false
    act(() => renderHarness())
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(screen.getByLabelText('消息输入'))

    // 4. Desktop (1200px): toggle click via fireEvent or focus inside composer must not hijack back to trigger
    showResultButton = true
    act(() => renderHarness())
    setWidth(section(), 1200)
    const freshTrigger = screen.getByRole('button', { name: '查看 1 个文件的改动' })
    freshTrigger.focus()
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))
    fireEvent.click(toggleBtn)
    expect(store.getState().visible).toBe(false)
    expect(document.activeElement).toBe(toggleBtn)

    freshTrigger.focus()
    await user.keyboard('{Enter}')
    const composer = screen.getByLabelText('消息输入')
    composer.focus()
    act(() => store.setVisible(false))
    expect(document.activeElement).toBe(composer)

    // Desktop click on non-focusable body area clears focusWithinRef -> closing via store does not steal focus
    freshTrigger.focus()
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))
    ;(document.activeElement as HTMLElement).blur()
    await act(async () => { await Promise.resolve() })
    act(() => store.setVisible(false))
    expect(document.activeElement).not.toBe(freshTrigger)

    // 5. Session switch resets opener and never focuses across sessions
    freshTrigger.focus()
    await user.keyboard('{Enter}')
    act(() => {
      store.setScope({ workspaceId: 'ws_1', sessionId: 'se_2' })
      renderHarness('se_2')
    })
    expect(document.activeElement).not.toBe(freshTrigger)
  })

  it('preserves opener capture across a microtask checkpoint between native capture and bubble, and prevents stopPropagation leakage', async () => {
    const user = userEvent.setup()
    let showResultButton = true
    const toggleRef = { current: null as HTMLButtonElement | null }
    const inputRef = { current: null as HTMLTextAreaElement | null }
    const renderHarness = (sessionId = 'se_1', foreground = true) => {
      root.render(
        <section className="chat-session-workspace">
          <ChatColumns
            store={store}
            foreground={foreground}
            returnFocusRef={toggleRef}
            fallbackFocusRef={inputRef}
            bodyProps={{ workspaceId: 'ws_1', sessionId }}
            center={() => (
              <div>
                <button
                  ref={el => { toggleRef.current = el }}
                  type="button"
                  onClick={() => store.toggleVisible()}
                >
                  显示执行面板
                </button>
                {showResultButton && (
                  <button
                    type="button"
                    onClick={() => store.openInspectorTab('changes', { taskRunId: 'task_1' })}
                  >
                    查看 1 个文件的改动
                  </button>
                )}
                <button
                  type="button"
                  onClick={e => {
                    e.stopPropagation()
                    store.openInspectorTab('changes', { taskRunId: 'task_stop_open' })
                  }}
                >
                  阻止冒泡并打开变更
                </button>
                <button
                  type="button"
                  onClick={e => {
                    e.stopPropagation()
                  }}
                >
                  阻止冒泡无关按钮
                </button>
                <button type="button" onClick={() => {}}>
                  普通无关按钮
                </button>
                <div
                  role="button"
                  tabIndex={0}
                  onKeyDown={e => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault()
                      store.openInspectorTab('changes', { taskRunId: 'task_role' })
                    }
                  }}
                >
                  自定义按钮打开变更
                </div>
                <textarea ref={el => { inputRef.current = el }} aria-label="消息输入" defaultValue="" />
              </div>
            )}
          />
        </section>,
      )
    }

    const withBrowserCaptureMicrotaskFlush = async (
      eventType: 'click' | 'keydown',
      target: HTMLElement,
      action: () => Promise<void>,
    ) => {
      const originalQueueMicrotask = globalThis.queueMicrotask
      const captured: VoidFunction[] = []
      let inCapture = false
      let flushedBetweenCaptureAndBubble = false
      let sawCaptureProbe = false

      const startCapture = () => {
        inCapture = true
      }
      const flushBeforeBubble = () => {
        inCapture = false
        flushedBetweenCaptureAndBubble = true
        while (captured.length > 0) {
          const cb = captured.shift()!
          cb()
        }
      }
      const captureProbe = () => {
        queueMicrotask(() => {
          sawCaptureProbe = true
        })
      }

      ;(globalThis as { queueMicrotask: typeof globalThis.queueMicrotask }).queueMicrotask = (cb) => {
        if (inCapture) {
          captured.push(cb)
          return
        }
        originalQueueMicrotask(cb)
      }
      document.addEventListener(eventType, startCapture, true)
      target.addEventListener(eventType, captureProbe, true)
      target.addEventListener(eventType, flushBeforeBubble, false)
      try {
        await action()
        expect(sawCaptureProbe).toBe(true)
        expect(flushedBetweenCaptureAndBubble).toBe(true)
      } finally {
        document.removeEventListener(eventType, startCapture, true)
        target.removeEventListener(eventType, captureProbe, true)
        target.removeEventListener(eventType, flushBeforeBubble, false)
        ;(globalThis as { queueMicrotask: typeof globalThis.queueMicrotask }).queueMicrotask = originalQueueMicrotask
      }
    }

    act(() => renderHarness())
    setWidth(section(), 320)

    const toggleBtn = screen.getByRole('button', { name: '显示执行面板' })
    const triggerBtn = screen.getByRole('button', { name: '查看 1 个文件的改动' })

    // 1. Real-browser microtask checkpoint between click capture and bubble on Enter activation at 320px.
    triggerBtn.focus()
    await withBrowserCaptureMicrotaskFlush('click', triggerBtn, async () => {
      await user.keyboard('{Enter}')
    })
    setWidth(section(), 320)
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '← 返回对话' }))
    await user.keyboard('{Enter}')
    expect(store.getState().visible).toBe(false)
    expect(document.activeElement).toBe(triggerBtn)

    // 2. Real-browser microtask checkpoint on mouse click activation at 320px.
    await withBrowserCaptureMicrotaskFlush('click', triggerBtn, async () => {
      await user.click(triggerBtn)
    })
    setWidth(section(), 320)
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '代码变更' }))
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '← 返回对话' }))
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(triggerBtn)

    // 3. Non-native [role="button"] Enter keydown with microtask checkpoint between keydown capture and bubble.
    const roleBtn = screen.getByRole('button', { name: '自定义按钮打开变更' })
    roleBtn.focus()
    await withBrowserCaptureMicrotaskFlush('keydown', roleBtn, async () => {
      await user.keyboard('{Enter}')
    })
    setWidth(section(), 320)
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(roleBtn)

    // 4. Child calling stopPropagation() AND opening inspector still preserves opener focus.
    const stopOpenBtn = screen.getByRole('button', { name: '阻止冒泡并打开变更' })
    await withBrowserCaptureMicrotaskFlush('click', stopOpenBtn, async () => {
      await user.click(stopOpenBtn)
    })
    setWidth(section(), 320)
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(stopOpenBtn)

    // 5. Child calling stopPropagation() WITHOUT opening inspector must not leak capture to a subsequent programmatic open.
    const stopNoopBtn = screen.getByRole('button', { name: '阻止冒泡无关按钮' })
    fireEvent.click(stopNoopBtn)
    act(() => {
      store.openInspectorTab('changes', { taskRunId: 'task_prog_same_tick' })
    })
    setWidth(section(), 320)
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(toggleBtn)

    // 6. Normal unrelated button click clears capture synchronously in bubble without hijacking subsequent programmatic open.
    const plainBtn = screen.getByRole('button', { name: '普通无关按钮' })
    await user.click(plainBtn)
    act(() => {
      store.openInspectorTab('changes', { taskRunId: 'task_prog_after_plain' })
    })
    setWidth(section(), 320)
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(toggleBtn)

    // 7. Fallback timer cancels synchronously on bubble/consume and flushes after stopPropagation no-op.
    const originalSetTimeout = window.setTimeout
    const originalClearTimeout = window.clearTimeout
    const zeroDelayTimers = new Map<number, VoidFunction>()
    const clearedIds = new Set<number>()
    let nextTimerId = 1000
    const setTimeoutSpy = vi.spyOn(window, 'setTimeout').mockImplementation(((fn: TimerHandler, delay?: number, ...args: unknown[]) => {
      if (delay === 0 && typeof fn === 'function') {
        const id = ++nextTimerId
        zeroDelayTimers.set(id, () => fn(...args))
        return id as unknown as ReturnType<typeof window.setTimeout>
      }
      return originalSetTimeout(fn, delay, ...args)
    }) as typeof window.setTimeout)
    const clearTimeoutSpy = vi.spyOn(window, 'clearTimeout').mockImplementation(((id?: ReturnType<typeof window.setTimeout>) => {
      if (typeof id === 'number') {
        clearedIds.add(id)
        if (zeroDelayTimers.delete(id)) return
      }
      originalClearTimeout(id)
    }) as typeof window.clearTimeout)
    try {
      const beforePlain = nextTimerId
      fireEvent.click(plainBtn)
      expect(nextTimerId).toBe(beforePlain + 1)
      expect(clearedIds.has(beforePlain + 1)).toBe(true)

      const beforeStopOpen = nextTimerId
      fireEvent.click(stopOpenBtn)
      expect(nextTimerId).toBeGreaterThan(beforeStopOpen)
      expect(clearedIds.has(beforeStopOpen + 1)).toBe(true)
      act(() => store.setVisible(false))

      const beforeStopNoop = nextTimerId
      fireEvent.click(stopNoopBtn)
      const stopNoopTimerId = beforeStopNoop + 1
      expect(nextTimerId).toBe(stopNoopTimerId)
      expect(clearedIds.has(stopNoopTimerId)).toBe(false)
      zeroDelayTimers.get(stopNoopTimerId)?.()
      zeroDelayTimers.delete(stopNoopTimerId)
      act(() => {
        store.openInspectorTab('changes', { taskRunId: 'task_prog_after_timer' })
      })
      setWidth(section(), 320)
      const backBtn = screen.getByRole('button', { name: '← 返回对话' })
      backBtn.focus()
      fireEvent.click(backBtn)
      expect(document.activeElement).toBe(toggleBtn)
    } finally {
      setTimeoutSpy.mockRestore()
      clearTimeoutSpy.mockRestore()
    }

    // 8. Toggle close and removed-trigger fallback keep working after capture changes.
    toggleBtn.focus()
    await withBrowserCaptureMicrotaskFlush('click', toggleBtn, async () => {
      await user.keyboard('{Enter}')
    })
    setWidth(section(), 320)
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(toggleBtn)

    await user.click(triggerBtn)
    setWidth(section(), 320)
    showResultButton = false
    act(() => renderHarness())
    await user.keyboard('{Shift>}{Tab}{/Shift}')
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(screen.getByLabelText('消息输入'))

    // 9. Workspace/session isolation and background mode remain unhijacked.
    showResultButton = true
    act(() => renderHarness())
    const restoredTrigger = screen.getByRole('button', { name: '查看 1 个文件的改动' })
    await user.click(restoredTrigger)
    act(() => {
      store.setScope({ workspaceId: 'ws_2', sessionId: 'se_9' })
      renderHarness('se_9', false)
    })
    expect(document.activeElement).not.toBe(restoredTrigger)
  })

  it('drives graph and NodeDetail from the same selected run in root sessions, isolates node selection per run, and stops background reads', async () => {
    const user = userEvent.setup()
    const gets: string[] = []
    const makeRunWire = (id: string, status: WorkflowRunWire['status'], startedAt: string): WorkflowRunWire => ({
      workflow_run_id: id,
      workflow_revision_id: `wrev_${id}`,
      root_task_run_id: `task_${id}`,
      status,
      row_version: 2,
      started_at: startedAt,
      completed_at: status === 'completed' ? '2026-12-04T00:02:00Z' : null,
      budget_snapshot: {
        max_agent_generation_requests: 10,
        default_node_max_agent_generation_requests: 3,
        admission_timeout_seconds: null,
        max_concurrency: 1,
      },
      admission_deadline_at: null,
      input_artifacts: [],
      result_status: status === 'completed' ? 'succeeded' : null,
      pending_terminal_intent: null,
      pause_requested: false,
      run_relation: 'initial',
      lineage_budget_root_run_id: id,
      parent_run_id: null,
      superseded_reason: null,
      allowed_actions: status === 'running' ? ['pause', 'cancel'] : [],
      unavailable_actions: {},
    })
    const currRun = makeRunWire('wrun_curr', 'running', '2026-12-04T00:10:00Z')
    const histRun = makeRunWire('wrun_hist', 'completed', '2026-12-04T00:01:00Z')
    const makeNode = (
      runId: string,
      nodeId: string,
      status: 'running' | 'queued' | 'completed',
      agentRunId: string | null,
    ) => ({
      node: {
        node_run_id: `nrun_${runId}_${nodeId}`,
        workflow_run_id: runId,
        node_id: nodeId,
        status,
        attempt: 1,
        row_version: 1,
        started_at: status === 'queued' ? null : '2026-12-04T00:01:00Z',
        completed_at: status === 'completed' ? '2026-12-04T00:02:00Z' : null,
        conversation_session_id: null,
        leaf_task_run_id: null,
        agent_run_id: agentRunId,
        effective_node_generation_request_cap: 3,
      },
      output_bindings: [],
      artifacts: [],
      approval_pending: false,
      agent_generation_request_count: status === 'queued' ? 0 : 1,
    })

    const runViews: Record<string, unknown> = {
      wrun_curr: {
        run: currRun,
        revision: {
          name: '多节点当前运行',
          nodes: [
            { node_id: 'alpha', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Current alpha objective' }, access_mode: 'read' },
            { node_id: 'beta', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Current beta objective' }, access_mode: 'write' },
            { node_id: 'gamma', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Uncreated gamma objective' }, access_mode: 'read' },
          ],
          edges: [
            { from_node_id: 'alpha', to_node_id: 'beta' },
            { from_node_id: 'beta', to_node_id: 'gamma' },
          ],
        },
        root_task: {
          task_run_id: 'task_wrun_curr',
          workspace_id: 'ws_1',
          session_id: 'se_1',
          status: 'open',
          row_version: 1,
          purpose: 'workflow',
          created_at: '2026-12-04T00:10:00Z',
          updated_at: '2026-12-04T00:10:00Z',
        },
        // gamma intentionally omitted to cover uncreated NodeRun handling
        nodes: [
          makeNode('wrun_curr', 'alpha', 'running', 'arun_curr_alpha'),
          makeNode('wrun_curr', 'beta', 'queued', null),
        ],
        effective_outputs: [],
        inherited_artifacts: [],
        agent_generation_request_count: 1,
        lineage_agent_generation_request_count: 1,
        pre_run_summary: {
          node_count: 3,
          models: ['p/m1'],
          max_concurrency: 1,
          max_agent_generation_requests: 10,
          writer_node_ids: ['beta'],
        },
        terminal_outcome: null,
      },
      wrun_hist: {
        run: histRun,
        revision: {
          name: '多节点历史运行',
          nodes: [
            { node_id: 'alpha', resolved_model_ref: { provider_id: 'p', model_id: 'm2' }, task_contract: { objective: 'History alpha objective' }, access_mode: 'read' },
            { node_id: 'beta', resolved_model_ref: { provider_id: 'p', model_id: 'm2' }, task_contract: { objective: 'History beta objective' }, access_mode: 'read' },
          ],
          edges: [{ from_node_id: 'alpha', to_node_id: 'beta' }],
        },
        root_task: {
          task_run_id: 'task_wrun_hist',
          workspace_id: 'ws_1',
          session_id: 'se_1',
          status: 'accepted',
          row_version: 2,
          purpose: 'workflow',
          created_at: '2026-12-04T00:01:00Z',
          updated_at: '2026-12-04T00:02:00Z',
        },
        nodes: [
          makeNode('wrun_hist', 'alpha', 'completed', 'arun_hist_alpha'),
          makeNode('wrun_hist', 'beta', 'completed', 'arun_hist_beta'),
        ],
        effective_outputs: [],
        inherited_artifacts: [],
        agent_generation_request_count: 2,
        lineage_agent_generation_request_count: 2,
        pre_run_summary: {
          node_count: 2,
          models: ['p/m2'],
          max_concurrency: 1,
          max_agent_generation_requests: 10,
          writer_node_ids: [],
        },
        terminal_outcome: null,
      },
    }

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        gets.push(url)
        if (url.includes('/replans')) return Response.json({ proposals: [] })
        if (url.endsWith('/workflow-runs/wrun_curr')) return Response.json({ view: runViews.wrun_curr })
        if (url.endsWith('/workflow-runs/wrun_hist')) return Response.json({ view: runViews.wrun_hist })
        if (url.includes('/workflow-runs?')) return Response.json({ workflow_runs: [currRun, histRun], next_cursor: null })
        if (url.includes('/tasks/')) {
          const id = url.split('/').pop() ?? 'task_wrun_curr'
          return Response.json({
            task: {
              task_run_id: id,
              workspace_id: 'ws_1',
              session_id: 'se_1',
              status: id.includes('hist') ? 'accepted' : 'open',
              row_version: 1,
              purpose: 'workflow',
              created_at: '2026-12-04T00:01:00Z',
              updated_at: '2026-12-04T00:02:00Z',
            },
          })
        }
        if (url.includes('/agent-runs/')) {
          const id = url.split('/').pop() ?? ''
          return Response.json({ agent_run_id: id, terminal_metrics: null })
        }
        if (url.includes('/task-plan')) {
          return Response.json({
            binding: { mode: 'initial' },
            draft: null,
            version: null,
            operations: [],
            generation: null,
            execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] },
            run: {
              workflow_run_id: 'wrun_curr',
              status: 'running',
              result_status: null,
              pause_requested: false,
              row_version: 2,
              lineage_root_run_id: 'wrun_curr',
              origin: 'initial',
              active_node_ids: ['alpha'],
              nodes: [
                { node_id: 'alpha', status: 'running' },
                { node_id: 'beta', status: 'queued' },
              ],
            },
            candidate: null,
            ownership: { role: 'root', issues: [], workflow_run_id: null },
            plan: null,
            allowed_actions: ['change'],
            control: { state: 'running' },
          })
        }
        return Response.json({})
      },
    })

    const syncStore = new SyncStore({ client, token: '' })
    syncStore.rememberRunSummaries([currRun, histRun])
    const planStore = new TaskPlanStore(client, 'ws_1', 'se_1')
    await planStore.refresh()
    gets.length = 0

    const renderColumns = () => {
      root.render(
        <section className="chat-session-workspace">
          <ChatColumns
            store={store}
            bodyProps={{
              client,
              workspaceId: 'ws_1',
              sessionId: 'se_1',
              syncStore,
              planStore,
              connection: 'live',
              runs: [{ run: currRun, view: null, nodeEventSeq: 0 }, { run: histRun, view: null, nodeEventSeq: 0 }],
              composerRunIds: new Set(['wrun_curr']),
              showRun: true,
            }}
            center={() => <div data-testid="center-chat">对话正文</div>}
          />
        </section>,
      )
    }

    act(() => {
      store.openInspectorTab('workflow')
      renderColumns()
    })
    setWidth(section(), 1200)

    await waitFor(() => expect(within(aside()).getByText('多节点当前运行')).toBeTruthy())
    expect(within(aside()).getByRole('button', { name: '修改后续计划' })).toBeTruthy()
    await waitFor(() => expect(within(aside()).getAllByTestId('workflow-graph-canvas')).toHaveLength(1))
    // Shared useRunView deduplicates TaskPlanPanel + WorkflowPanel into one fetch.
    expect(gets.filter((url) => url.endsWith('/workflow-runs/wrun_curr'))).toHaveLength(1)

    // Click node `alpha` in the single TaskPlanPanel graph -> opens NodeDetail in WorkflowPanel.
    fireEvent.click(within(aside()).getByTestId('rf__node-alpha'))
    const currAlphaDetail = await within(aside()).findByRole('region', { name: '节点 alpha 详情' })
    expect(within(currAlphaDetail).getByText('Current alpha objective')).toBeTruthy()
    expect(within(currAlphaDetail).getByText('运行中')).toBeTruthy()

    // Click uncreated node `gamma` -> renders missing-record notice without crashing.
    fireEvent.click(within(aside()).getByTestId('rf__node-gamma'))
    await waitFor(() => expect(aside().textContent).toContain('尚未创建运行记录。'))
    expect(within(aside()).queryByRole('region', { name: '节点 alpha 详情' })).toBeNull()

    // Re-select `alpha` on wrun_curr, then switch to historical wrun_hist with the same node_id.
    fireEvent.click(within(aside()).getByTestId('rf__node-alpha'))
    await within(aside()).findByRole('region', { name: '节点 alpha 详情' })

    await user.click(within(aside()).getByRole('button', { name: /第 1 次运行/ }))
    await waitFor(() => expect(within(aside()).getByText('多节点历史运行')).toBeTruthy())
    expect(within(aside()).queryByRole('button', { name: '修改后续计划' })).toBeNull()
    expect(within(aside()).getAllByTestId('workflow-graph-canvas')).toHaveLength(1)
    // Node selection is isolated per run: wrun_curr's alpha detail must not linger on wrun_hist.
    expect(within(aside()).queryByRole('region', { name: '节点 alpha 详情' })).toBeNull()
    expect(within(aside()).queryByTestId('rf__node-gamma')).toBeNull()
    expect(within(within(aside()).getByTestId('rf__node-alpha')).getByText('已完成')).toBeTruthy()

    // Clicking `alpha` in wrun_hist opens wrun_hist's NodeDetail.
    fireEvent.click(within(aside()).getByTestId('rf__node-alpha'))
    const histAlphaDetail = await within(aside()).findByRole('region', { name: '节点 alpha 详情' })
    expect(within(histAlphaDetail).getByText('History alpha objective')).toBeTruthy()
    expect(within(histAlphaDetail).getByText('已完成')).toBeTruthy()

    // Switching back to wrun_curr restores wrun_curr's isolated selection and graph.
    await user.click(within(aside()).getByRole('button', { name: /第 2 次运行/ }))
    await waitFor(() => expect(within(aside()).getByText('多节点当前运行')).toBeTruthy())
    expect(within(aside()).getByRole('button', { name: '修改后续计划' })).toBeTruthy()
    const restoredCurrDetail = await within(aside()).findByRole('region', { name: '节点 alpha 详情' })
    expect(within(restoredCurrDetail).getByText('Current alpha objective')).toBeTruthy()

    // Compact vs desktop control ownership on the active multi-node run:
    expect(within(aside()).queryByRole('button', { name: '暂停工作流' })).toBeNull()
    setWidth(section(), 600)
    expect(aside().dataset.layoutMode).toBe('compact')
    expect(within(aside()).getByRole('button', { name: '暂停工作流' })).toBeTruthy()
    setWidth(section(), 1200)
    expect(within(aside()).queryByRole('button', { name: '暂停工作流' })).toBeNull()

    // Backgrounding the workflow Inspector (hiding the panel) must not issue additional workflow reads.
    act(() => store.setVisible(false))
    const readsBeforeBackground = gets.length
    act(() => {
      syncStore.rememberRunSummaries([{ ...currRun, row_version: 3 }])
      renderColumns()
    })
    await new Promise((resolve) => setTimeout(resolve, 200))
    expect(gets.slice(readsBeforeBackground)).toEqual([])
  })

  it('supports published multi-node runs, direct single-node runs, and node-session focus localization', async () => {
    const makeRunWire = (id: string): WorkflowRunWire => ({
      workflow_run_id: id,
      workflow_revision_id: `wrev_${id}`,
      root_task_run_id: `task_${id}`,
      status: 'running',
      row_version: 1,
      started_at: '2026-12-04T00:05:00Z',
      completed_at: null,
      budget_snapshot: {
        max_agent_generation_requests: 10,
        default_node_max_agent_generation_requests: 3,
        admission_timeout_seconds: null,
        max_concurrency: 1,
      },
      admission_deadline_at: null,
      input_artifacts: [],
      result_status: null,
      pending_terminal_intent: null,
      pause_requested: false,
      run_relation: 'initial',
      lineage_budget_root_run_id: id,
      parent_run_id: null,
      superseded_reason: null,
      allowed_actions: ['pause', 'cancel'],
      unavailable_actions: {},
    })
    const publishedRun = makeRunWire('wrun_pub')
    const directRun = makeRunWire('wrun_direct')
    const nodeRun = makeRunWire('wrun_node')

    let ownershipRole: 'root' | 'node' = 'root'
    let planHasRun = false

    const makeNode = (runId: string, nodeId: string, status: 'running' | 'completed') => ({
      node: {
        node_run_id: `nrun_${runId}_${nodeId}`,
        workflow_run_id: runId,
        node_id: nodeId,
        status,
        attempt: 1,
        row_version: 1,
        started_at: '2026-12-04T00:05:00Z',
        completed_at: status === 'completed' ? '2026-12-04T00:06:00Z' : null,
        conversation_session_id: null,
        leaf_task_run_id: null,
        agent_run_id: null,
        effective_node_generation_request_cap: 3,
      },
      output_bindings: [],
      artifacts: [],
      approval_pending: false,
      agent_generation_request_count: 1,
    })

    const runViews: Record<string, unknown> = {
      wrun_pub: {
        run: publishedRun,
        revision: {
          name: '已发布多节点工作流',
          nodes: [
            { node_id: 'plan', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Published plan step' }, access_mode: 'read' },
            { node_id: 'ship', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Published ship step' }, access_mode: 'write' },
          ],
          edges: [{ from_node_id: 'plan', to_node_id: 'ship' }],
        },
        nodes: [makeNode('wrun_pub', 'plan', 'completed'), makeNode('wrun_pub', 'ship', 'running')],
        effective_outputs: [],
        inherited_artifacts: [],
        agent_generation_request_count: 2,
        lineage_agent_generation_request_count: 2,
        pre_run_summary: { node_count: 2, models: ['p/m1'], max_concurrency: 1, max_agent_generation_requests: 10, writer_node_ids: ['ship'] },
        terminal_outcome: null,
      },
      wrun_direct: {
        run: directRun,
        revision: {
          name: '单节点直接运行',
          nodes: [
            { node_id: 'solo', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Solo direct task' }, access_mode: 'read' },
          ],
          edges: [],
        },
        nodes: [makeNode('wrun_direct', 'solo', 'running')],
        effective_outputs: [],
        inherited_artifacts: [],
        agent_generation_request_count: 1,
        lineage_agent_generation_request_count: 1,
        pre_run_summary: { node_count: 1, models: ['p/m1'], max_concurrency: 1, max_agent_generation_requests: 10, writer_node_ids: [] },
        terminal_outcome: null,
      },
      wrun_node: {
        run: nodeRun,
        revision: {
          name: '节点会话所属工作流',
          nodes: [
            { node_id: 'prep', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Prep step' }, access_mode: 'read' },
            { node_id: 'work', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: 'Focused node step' }, access_mode: 'write' },
          ],
          edges: [{ from_node_id: 'prep', to_node_id: 'work' }],
        },
        nodes: [makeNode('wrun_node', 'prep', 'completed'), makeNode('wrun_node', 'work', 'running')],
        effective_outputs: [],
        inherited_artifacts: [],
        agent_generation_request_count: 2,
        lineage_agent_generation_request_count: 2,
        pre_run_summary: { node_count: 2, models: ['p/m1'], max_concurrency: 1, max_agent_generation_requests: 10, writer_node_ids: ['work'] },
        terminal_outcome: null,
      },
    }

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        if (url.includes('/replans')) return Response.json({ proposals: [] })
        if (url.endsWith('/workflow-runs/wrun_pub')) return Response.json({ view: runViews.wrun_pub })
        if (url.endsWith('/workflow-runs/wrun_direct')) return Response.json({ view: runViews.wrun_direct })
        if (url.endsWith('/workflow-runs/wrun_node')) return Response.json({ view: runViews.wrun_node })
        if (url.includes('/workflow-runs?')) return Response.json({ workflow_runs: [], next_cursor: null })
        if (url.includes('/tasks/')) {
          const id = url.split('/').pop() ?? 'task_wrun_pub'
          return Response.json({
            task: {
              task_run_id: id,
              workspace_id: 'ws_1',
              session_id: 'se_1',
              status: 'open',
              row_version: 1,
              purpose: 'workflow',
              created_at: '2026-12-04T00:05:00Z',
              updated_at: '2026-12-04T00:05:00Z',
            },
          })
        }
        if (url.includes('/task-plan')) {
          return Response.json({
            binding: null,
            draft: null,
            version: null,
            operations: [],
            generation: null,
            execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] },
            run: planHasRun ? { workflow_run_id: 'wrun_direct', status: 'running', result_status: null, pause_requested: false, row_version: 1, lineage_root_run_id: 'wrun_direct', origin: 'initial', active_node_ids: ['solo'], nodes: [{ node_id: 'solo', status: 'running' }] } : null,
            candidate: null,
            ownership: ownershipRole === 'node'
              ? { role: 'node', issues: [], node_run_id: 'nrun_wrun_node_work', node_id: 'work', node_status: 'running', node_attempt: 1, workflow_run_id: 'wrun_node', workflow_status: 'running', root_task_run_id: 'task_wrun_node', root_session_id: 'se_root', plan: null }
              : { role: 'root', issues: [], workflow_run_id: null },
            plan: null,
            allowed_actions: [],
            control: null,
          })
        }
        return Response.json({})
      },
    })

    const syncStore = new SyncStore({ client, token: '' })
    syncStore.rememberRunSummaries([publishedRun, directRun, nodeRun])
    const planStore = new TaskPlanStore(client, 'ws_1', 'se_1')
    await planStore.refresh()

    const renderCase = (runs: WorkflowRunWire[], showRun: boolean, focusNodeId?: string | null) => {
      root.render(
        <section className="chat-session-workspace">
          <ChatColumns
            store={store}
            bodyProps={{
              client,
              workspaceId: 'ws_1',
              sessionId: 'se_1',
              syncStore,
              planStore,
              connection: 'live',
              runs: runs.map((run) => ({ run, view: null, nodeEventSeq: 0 })),
              showRun,
              focusNodeId,
            }}
            center={() => <div>正文</div>}
          />
        </section>,
      )
    }

    // 1. Published multi-node workflow run (plan.run === null): WorkflowPanel shows the single graph and NodeDetail.
    act(() => {
      store.openInspectorTab('workflow', { workflowRunId: 'wrun_pub' })
      renderCase([publishedRun], true)
    })
    setWidth(section(), 1200)
    await waitFor(() => expect(within(aside()).getByText('已发布多节点工作流')).toBeTruthy())
    expect(within(aside()).getAllByTestId('workflow-graph-canvas')).toHaveLength(1)
    fireEvent.click(within(aside()).getByTestId('rf__node-ship'))
    const shipDetail = await within(aside()).findByRole('region', { name: '节点 ship 详情' })
    expect(within(shipDetail).getByText('Published ship step')).toBeTruthy()

    // 2. Single-node direct run (with showRun: true): uses DirectNodeCard (no canvas) and auto-opens NodeDetail.
    planHasRun = true
    await planStore.refresh()
    act(() => {
      store.openInspectorTab('workflow', { workflowRunId: 'wrun_direct' })
      renderCase([directRun], true)
    })
    await waitFor(() => expect(within(aside()).getByText('单节点直接运行')).toBeTruthy())
    expect(within(aside()).queryByTestId('workflow-graph-canvas')).toBeNull()
    const soloDetail = await within(aside()).findByRole('region', { name: '节点 solo 详情' })
    expect(within(soloDetail).getByText('Solo direct task')).toBeTruthy()

    // 3. Node session localization: focuses the owning run and opens the owning node's detail.
    ownershipRole = 'node'
    planHasRun = false
    await planStore.refresh()
    act(() => {
      store.openInspectorTab('workflow', {})
      renderCase([nodeRun], false, 'work')
    })
    await waitFor(() => expect(within(aside()).getByText('节点会话所属工作流')).toBeTruthy())
    expect(within(aside()).getAllByTestId('workflow-graph-canvas')).toHaveLength(1)
    const workDetail = await within(aside()).findByRole('region', { name: '节点 work 详情' })
    expect(within(workDetail).getByText('Focused node step')).toBeTruthy()
  })
})
