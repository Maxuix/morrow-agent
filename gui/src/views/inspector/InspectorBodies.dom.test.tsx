// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../../api/client'
import type { LearningPage, ResolvedContext } from '../../api/management'
import { InspectorStore, type InspectorScope } from '../../state/inspector'
import { inspectorResources } from '../../state/inspectorResources'
import { SyncStore } from '../../state/sync'
import { TaskPlanStore } from '../../state/taskPlan'
import { ChatInspector } from './ChatInspector'

const scope: InspectorScope = { workspaceId: 'ws_1', sessionId: 'se_1' }

const contextFixture: ResolvedContext = {
  workspace_id: 'ws_1',
  session_id: 'se_1',
  task_run_id: 'task_1',
  agent_run_id: 'arun_123',
  available_runs: [{
    agent_run_id: 'arun_123',
    label: '当前会话 · 对话运行 · 2026-01-01 10:00',
    task_title: '当前会话',
    node_id: null,
    node_title: null,
    created_at: '2026-01-01T10:00:00+00:00',
  }],
  status: 'resolved',
  preferences: [{
    preference_id: 'pref_1', statement: '默认使用中文。', scope: 'workspace', revision: 1,
    updated_at: '2026-01-01T10:00:00+00:00',
  }],
  profile: {
    name: 'Morrow', summary: '项目摘要', goals: ['完成交付'], tech_stack: ['Python'],
    constraints: [], conventions: ['运行离线测试'],
  },
  source_revisions: [],
  preference_digest: 'secret_digest_should_not_render',
  omitted_count: 0,
  refresh_status: 'ok',
  prompt_constraints: {
    availability: 'available',
    message: null,
    sections: [
      { kind: 'profile', label: '提示配置', available: true, summary: '已冻结提示配置引用；正文不在历史投影中。' },
      { kind: 'role', label: '角色约束', available: true, summary: '已冻结角色约束摘要；正文不在历史投影中。' },
      { kind: 'project_instructions', label: '项目指令', available: true, summary: '已记录项目指令来源元数据。', sources: [{ path: 'AGENTS.md', scope: 'workspace', byte_count: 128 }] },
    ],
  },
  knowledge: [],
  memory_selection_id: null,
  pending_learning_count: 0,
  convention_count: 1,
  language: null,
  verbosity: null,
}

const learningFixture: LearningPage = {
  candidates: [{
    expired: false,
    candidate: {
      candidate_id: 'lcn_123', candidate_type: 'profile', status: 'proposed', row_version: 1,
      semantic_key: 'communication.language', proposed_scope: 'workspace',
      proposed_payload: { path: 'summary', value: '中文' },
    },
    evidence: [{ evidence_id: 'lev_1', source_kind: 'user_turn', excerpt_redacted: '默认使用中文。' }],
    target: { statement: null, reason: null }, conflicts: [],
    source: { kind: 'task', known: true, session_id: 'se_1', task_run_id: 'task_1' },
  }],
  proposals: [],
  next_cursor: null,
  limit: 50,
  candidate_count: 1,
  proposal_count: 0,
  total_count: 1,
  unknown_source_count: 0,
  source_scope: 'session',
}

function jsonResponse(value: unknown) {
  return new Response(JSON.stringify(value), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  })
}

function Harness({ store, client }: { store: InspectorStore; client: ApiClient }) {
  return <ChatInspector
    store={store}
    bodyProps={{ client, workspaceId: scope.workspaceId, sessionId: scope.sessionId, currentTaskRunId: 'task_1' }}
  />
}

describe('Inspector context and learning bodies', () => {
  let container: HTMLDivElement
  let root: Root
  let store: InspectorStore
  let calls: { url: string; method: string; body: string | undefined }[]
  let client: ApiClient

  beforeEach(() => {
    sessionStorage.clear()
    inspectorResources.clear()
    calls = []
    client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (url, init) => {
        const path = String(url)
        calls.push({ url: path, method: init?.method ?? 'GET', body: typeof init?.body === 'string' ? init.body : undefined })
        if (path.includes('/management/context')) return jsonResponse(contextFixture)
        if (path.includes('/management/learning-decision/')) return jsonResponse({ result: { status: 'applied' } })
        if (path.includes('/management/learning')) return jsonResponse(learningFixture)
        return jsonResponse({})
      },
    })
    store = new InspectorStore()
    store.setScope(scope)
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    inspectorResources.clear()
  })

  it('loads only the active body and keeps frozen context identifiers out of visible text', async () => {
    act(() => {
      store.openInspectorTab('context')
      store.openInspectorTab('learning')
      root.render(<Harness store={store} client={client} />)
    })
    await act(async () => { await Promise.resolve() })
    expect(calls.filter(call => call.method === 'GET').map(call => call.url)).toEqual([
      '/v1/management/learning?session_id=se_1&task_run_id=task_1&page=0',
    ])

    await act(async () => {
      store.activateTab('context')
      await Promise.resolve()
    })
    expect(calls.filter(call => call.method === 'GET').map(call => call.url)).toContain(
      '/v1/management/context?session_id=se_1&task_run_id=task_1',
    )
    expect(container.textContent).toContain('当前会话 · 对话运行')
    expect(container.textContent).toContain('提示配置 · 已记录')
    expect(container.textContent).not.toContain('arun_123')
    expect(container.textContent).not.toContain('secret_digest_should_not_render')
  })

  it('uses existing learning decisions and refreshes the same scoped collection', async () => {
    act(() => {
      store.openInspectorTab('learning')
      root.render(<Harness store={store} client={client} />)
    })
    await act(async () => { await Promise.resolve() })
    expect(screen.getByText('当前任务')).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: '接受候选' }))
    await act(async () => { await Promise.resolve(); await Promise.resolve() })

    const decision = calls.find(call => call.method === 'POST')
    expect(decision?.url).toBe('/v1/management/learning-decision/lcn_123')
    expect(decision?.body).toContain('command_id')
    expect(calls.filter(call => call.method === 'GET').every(call => call.url.includes('session_id=se_1'))).toBe(true)
    expect(screen.getByRole('status').textContent).toContain('审阅决定已提交')
    expect(container.textContent).toContain('接受后作用于：当前项目画像')
  })

  it('hides counts and pager when learning has 0 items, hides next page on single page, and syncs scope on workspace/task switch', async () => {
    let taskMode = 'empty'
    const pageClient = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async url => {
        const path = String(url)
        if (path.includes('task_run_id=task_empty')) {
          return jsonResponse({
            candidates: [], proposals: [], next_cursor: null, limit: 50,
            candidate_count: 0, proposal_count: 0, total_count: 0, unknown_source_count: 0, source_scope: 'task',
          })
        }
        if (path.includes('task_run_id=task_single')) {
          return jsonResponse({
            ...learningFixture,
            next_cursor: null,
            source_scope: 'task',
          })
        }
        if (path.includes('task_run_id=task_multi')) {
          return jsonResponse({
            ...learningFixture,
            next_cursor: 'cursor_2',
            source_scope: 'task',
          })
        }
        return jsonResponse({ ...learningFixture, source_scope: taskMode === 'ws2' ? 'workspace' : 'session' })
      },
    })
    const onNavigate = vi.fn()
    act(() => {
      store.openInspectorTab('learning')
      root.render(
        <ChatInspector
          store={store}
          bodyProps={{ client: pageClient, workspaceId: 'ws_1', sessionId: 'se_1', currentTaskRunId: 'task_empty', onNavigate }}
        />,
      )
    })
    expect(await screen.findByText('本任务没有待审阅的学习候选。')).toBeTruthy()
    expect(container.textContent).not.toContain('候选 0')
    expect(screen.queryByRole('button', { name: '上一页' })).toBeNull()
    expect(screen.queryByRole('button', { name: '下一页' })).toBeNull()
    await userEvent.setup().click(screen.getByRole('button', { name: '查看项目学习记录' }))
    expect(onNavigate).toHaveBeenCalledWith({ kind: 'knowledge', section: 'knowledge', focus: 'learning' })

    // Single page with items: no 下一页 button
    act(() => {
      root.render(
        <ChatInspector
          store={store}
          bodyProps={{ client: pageClient, workspaceId: 'ws_1', sessionId: 'se_1', currentTaskRunId: 'task_single', onNavigate }}
        />,
      )
    })
    expect(await screen.findByText('当前项目画像')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '下一页' })).toBeNull()

    // Multi page + workspace switch updates header & scope synchronously
    act(() => {
      root.render(
        <ChatInspector
          store={store}
          bodyProps={{ client: pageClient, workspaceId: 'ws_1', sessionId: 'se_1', currentTaskRunId: 'task_multi', onNavigate }}
        />,
      )
    })
    expect(await screen.findByRole('button', { name: '下一页' })).toBeTruthy()

    taskMode = 'ws2'
    const ws2Store = new InspectorStore()
    ws2Store.setScope({ workspaceId: 'ws_2', sessionId: 'se_2' })
    act(() => {
      ws2Store.openInspectorTab('learning')
      root.render(
        <ChatInspector
          store={ws2Store}
          bodyProps={{ client: pageClient, workspaceId: 'ws_2', sessionId: 'se_2', currentTaskRunId: null, onNavigate }}
        />,
      )
    })
    expect(await screen.findByText('学习审阅 · 当前项目')).toBeTruthy()
  })

  it('shows only one empty conclusion in PlanWorkflowInspector for ordinary tasks without generating plans or runs, and jumps to current step when active', async () => {
    const postCalls: string[] = []
    const wfClient = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (url, init) => {
        const path = String(url)
        if ((init?.method ?? 'GET') !== 'GET') postCalls.push(path)
        if (path.includes('/task-plan')) {
          return jsonResponse({
            draft: null, version: null, run: null, candidate: null, generation: null,
            operations: [], binding: null, plan: null, ownership: null, allowed_actions: [],
            control: { state: 'none' }, execution: { allowed: false, binding_started: false, blockers: [] },
          })
        }
        return jsonResponse({ workflow_runs: [], next_cursor: null })
      },
    })
    const syncStore = new SyncStore({ client: wfClient, token: '' })
    const planStore = new TaskPlanStore(wfClient, 'ws_1', 'se_1')
    await planStore.refresh()
    const onNavigate = vi.fn()

    act(() => {
      store.openInspectorTab('workflow')
      root.render(
        <ChatInspector
          store={store}
          bodyProps={{ client: wfClient, workspaceId: 'ws_1', sessionId: 'se_1', syncStore, planStore, connection: 'live', runs: [], onNavigate }}
        />,
      )
    })
    expect(await screen.findByText('这次任务没有计划')).toBeTruthy()
    expect(container.textContent).not.toContain('未生成计划')
    expect(container.textContent).not.toContain('暂无运行记录')
    await userEvent.setup().click(screen.getByRole('button', { name: '前往创建计划' }))
    expect(onNavigate).toHaveBeenCalledWith({ kind: 'editor', target: 'workflows' })
    expect(postCalls).toEqual([])
  })

  it('shows progress, blockers, pending confirmation and direct jump to active step when plan/run exists', async () => {
    vi.stubGlobal('ResizeObserver', class {
      observe() {}
      unobserve() {}
      disconnect() {}
    })
    try {
      const wfClient = new ApiClient({
        baseUrl: '',
        token: '',
        fetchImpl: async url => {
          const path = String(url)
          if (path.includes('/task-plan')) {
            return jsonResponse({
              draft: null,
              version: null,
              run: {
                workflow_run_id: 'wrun_1',
                status: 'paused',
                result_status: null,
                pause_requested: true,
                row_version: 2,
                lineage_root_run_id: 'wrun_1',
                origin: 'initial',
                active_node_ids: ['implement'],
                nodes: [
                  { node_id: 'plan', status: 'completed' },
                  { node_id: 'implement', status: 'paused' },
                ],
              },
              candidate: {
                candidate_id: 'cand_1',
                origin: 'replan',
                parent_run_id: 'wrun_1',
                past_node_ids: ['plan'],
                stable: true,
              },
              generation: null,
              operations: [],
              binding: { mode: 'initial', planning_binding_id: 'pb_1', status: 'active' },
              plan: null,
              ownership: { role: 'root', issues: [], workflow_run_id: null },
              allowed_actions: [],
              control: { state: 'paused' },
              execution: { allowed: false, binding_started: true, blockers: ['invalid_draft'] },
            })
          }
          if (path.includes('/replans')) return jsonResponse({ proposals: [] })
          if (path.includes('/tasks/')) {
            return jsonResponse({
              task: {
                task_run_id: 'task_1',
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
          if (path.includes('/workflow-runs/wrun_1')) {
            return jsonResponse({
              view: {
                run: {
                  workflow_run_id: 'wrun_1',
                  workflow_definition_id: 'def_1',
                  workflow_revision_id: 'rev_1',
                  status: 'paused',
                  run_relation: 'initial',
                  root_task_run_id: 'task_1',
                  result_status: null,
                  pause_requested: true,
                  row_version: 2,
                  budget_snapshot: { max_agent_generation_requests: 10 },
                  allowed_actions: ['resume', 'cancel'],
                  unavailable_actions: {},
                },
                revision: {
                  workflow_revision_id: 'rev_1',
                  source: {
                    name: '验证计划',
                    nodes: [
                      { node_id: 'plan', role: 'research', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: '梳理现状' }, access_mode: 'read' },
                      { node_id: 'implement', role: 'implementation', resolved_model_ref: { provider_id: 'p', model_id: 'm1' }, task_contract: { objective: '修复界面' }, access_mode: 'write' },
                    ],
                    edges: [{ from_node_id: 'plan', to_node_id: 'implement' }],
                  },
                },
                nodes: [
                  {
                    node: {
                      node_run_id: 'nr_1', workflow_run_id: 'wrun_1', node_id: 'plan', status: 'completed',
                      attempt: 1, row_version: 1, started_at: '2026-12-04T00:05:00Z', completed_at: '2026-12-04T00:06:00Z',
                      conversation_session_id: null, leaf_task_run_id: null, agent_run_id: null, effective_node_generation_request_cap: 3,
                    },
                    output_bindings: [],
                    artifacts: [],
                    approval_pending: false,
                    agent_generation_request_count: 1,
                    execution: null,
                  },
                  {
                    node: {
                      node_run_id: 'nr_2', workflow_run_id: 'wrun_1', node_id: 'implement', status: 'paused',
                      attempt: 1, row_version: 1, started_at: '2026-12-04T00:06:00Z', completed_at: null,
                      conversation_session_id: null, leaf_task_run_id: null, agent_run_id: null, effective_node_generation_request_cap: 3,
                    },
                    output_bindings: [],
                    artifacts: [],
                    approval_pending: false,
                    agent_generation_request_count: 1,
                    execution: null,
                  },
                ],
                pre_run_summary: {
                  node_count: 2,
                  models: ['p/m1'],
                  max_agent_generation_requests: 10,
                  max_concurrency: 1,
                  writer_node_ids: ['implement'],
                },
                agent_generation_request_count: 1,
                lineage_agent_generation_request_count: 1,
                effective_outputs: [],
                inherited_artifacts: [],
                pending_replan_count: 1,
              },
            })
          }
          return jsonResponse({ workflow_runs: [], next_cursor: null })
        },
      })
      const syncStore = new SyncStore({ client: wfClient, token: '' })
      const planStore = new TaskPlanStore(wfClient, 'ws_1', 'se_1')
      await planStore.refresh()
      act(() => {
        store.openInspectorTab('workflow')
        root.render(
          <ChatInspector
            store={store}
            bodyProps={{ client: wfClient, workspaceId: 'ws_1', sessionId: 'se_1', syncStore, planStore, connection: 'live', showRun: true }}
          />,
        )
      })
      expect(await screen.findByText(/进度：已暂停 · 1\/2 步完成/)).toBeTruthy()
      expect(screen.getByText(/阻塞：当前草稿未通过完整校验/)).toBeTruthy()
      expect(screen.getByText(/待确认：计划调整待确认/)).toBeTruthy()
      await userEvent.setup().click(screen.getByRole('button', { name: '定位当前步骤（implement）' }))
      expect(await screen.findByRole('region', { name: '节点 implement 详情' })).toBeTruthy()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
