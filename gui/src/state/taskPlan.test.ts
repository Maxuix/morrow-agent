import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../api/client'
import type { TaskPlanControlWire, TaskPlanViewWire } from '../api/types'
import { TaskPlanStore } from '../state/taskPlan'
import { planRunTopologyDefault } from '../views/lib/taskPlan'

interface Call { url: string; method: string | undefined; body: unknown }
const responses = new Map<string, unknown>()

beforeEach(() => { responses.clear() })

const currentControl: TaskPlanControlWire = {
  state: 'none',
  allowed_intents: [],
  hint: '',
  resume_available: false,
  cancel_available: false,
  start_available: false,
  repair_available: false,
  target: {
    workflow_run_id: null,
    run_status: null,
    run_row_version: null,
    pause_requested: false,
    planning_operation_id: null,
    binding_id: null,
    binding_mode: null,
    draft_id: null,
    draft_version: null,
    execution_digest: null,
  },
  allowed_actions: [],
}

function client(): { api: ApiClient; calls: Call[] } {
  const calls: Call[] = []
  const api = new ApiClient({
    baseUrl: '', token: 'test',
    fetchImpl: async (url, init) => {
      const plain = String(url).replace(/\?.*$/, '')
      calls.push({ url: String(url), method: init?.method, body: init?.body === undefined ? null : JSON.parse(String(init?.body)) })
      const key = `${init?.method ?? 'GET'} ${plain}`
      for (const [pattern, value] of responses) {
        // Patterns are full method+path prefixes; the more specific route is
        // inserted first, so `/task-plan/nodes` wins over `/task-plan`.
        if (!key.startsWith(pattern)) continue
        if (value === 'network') throw new TypeError('simulated network failure')
        if (value === 'conflict409') return new Response(JSON.stringify({ error: { code: 'stale', message: 'Plan version changed' } }), { status: 409 })
        return new Response(JSON.stringify(value), { status: 200 })
      }
      return new Response(JSON.stringify({ error: { code: 'not_found', message: 'missing stub' } }), { status: 404 })
    },

  })
  return { api, calls }
}

function operationView(status: import('../api/types').PlanningOperationStatus, draftStatus: 'valid' | 'invalid' | null = null): TaskPlanViewWire {
  const draft = draftStatus === null ? null : {
    draft: { draft_id: 'wdraft_1', workspace_id: 'w', source: { workflow_definition_id: 'task_x', name: '目标', description: '', tags: [], origin: 'user' as const, input_contract: { kind: 'TaskContract' as const, version: 1 as const }, required_outputs: [], edges: [], default_budget: { max_agent_generation_requests: null, default_node_max_agent_generation_requests: null, admission_timeout_seconds: null, max_concurrency: 1 }, nodes: [] }, source_hash: 'a'.repeat(64), base_workflow_revision_id: null, base_head_row_version: 0, base_source_revision: 0, base_definition_source_hash: null, status: draftStatus as import('../api/types').WorkflowDraftWire['status'], diagnostics: [], frozen_workflow_revision_id: null, row_version: 2, created_at: '', updated_at: '' },
    stale_reasons: [],
  }
  const version = draftStatus === null ? null : {
    draft_id: 'wdraft_1', version: 2,
    node_metadata: { work: { title: '工作', responsibility: 'implementation' as const, agent_selection: 'preset:general', model_choice: null, generation_choice: null, x: null, y: null } },
    execution_selections: { work: { model: { provider_id: 'p', model_id: 'm' }, generation: null, model_source: 'session', generation_source: 'session', agent_ref: { definition_id: 'builtin_general', version_id: 'adev_1', content_hash: 'a'.repeat(64) } } },
    created_from: 'llm_generate' as const, command_id: 'cmd_old', summary: '', validation_digest: 'b'.repeat(64), created_at: '',
  }
  return {
    binding: { planning_binding_id: 'wplan_a', workspace_id: 'w', session_id: 's', origin_interaction_id: 'm', mode: 'initial' as const, parent_run_id: null, parent_revision_id: null, current_draft_id: draft === null ? null : 'wdraft_1', context_ref: { conversation_position: 0, attachments: [], constraints: [], settings_revision: 0, model: { provider_id: 'p', model_id: 'm' }, generation: {}, settings_digest: 'a'.repeat(64) }, status: 'active', row_version: 1, created_at: '', updated_at: '' },
    draft,
    version,
    operations: [{ planning_operation_id: 'wop_1', workspace_id: 'w', session_id: 's', planning_binding_id: 'wplan_a', operation: 'generate', command_id: 'cmd_old', base_draft_id: null, base_draft_version: 0, status, result_draft_id: null, result_draft_version: null, error_code: null, diagnostics: [], cancelled_at: null, cancel_reason: null, row_version: 1, created_at: '', updated_at: '' }],
    generation: status === 'running' || status === 'queued'
      ? { planning_operation_id: 'wop_1', status }
      : null,
    execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] },
    run: null,
    candidate: null,
    ownership: null,
    plan: null,
    allowed_actions: [],
    control: currentControl,
  }
}

describe('TaskPlanStore submission identity', () => {
  it('generates a fresh draft after a run, revises it despite the old run, then starts it', async () => {
    const consumed = operationView('succeeded', 'valid')
    consumed.execution.binding_started = true
    consumed.run = {workflow_run_id: 'wrun_previous', status: 'completed', result_status: 'succeeded',
      lineage_root_run_id: null, origin: 'initial', active_node_ids: [], nodes: []}

    const fresh = structuredClone(consumed)
    fresh.binding!.planning_binding_id = 'wplan_new'
    fresh.binding!.current_draft_id = 'wdraft_new'
    fresh.draft!.draft.draft_id = 'wdraft_new'
    fresh.draft!.draft.row_version = 1
    fresh.execution = {...fresh.execution, binding_started: false,
      allowed: true, digest: 'digest_1', draft_id: 'wdraft_new', draft_version: 1}
    fresh.control = {...fresh.control, state: 'draft', start_available: true}
    fresh.allowed_actions = ['start']

    const path = '/v1/workspaces/w/sessions/s/task-plan'
    responses.set(`GET ${path}`, consumed)
    responses.set(`POST ${path}/start`, {run: {workflow_run_id: 'wrun_new'}})
    responses.set(`POST ${path}`, {})
    const {api, calls} = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    expect(planRunTopologyDefault(store.getState().view)).toBe(true)
    responses.set(`GET ${path}`, fresh)
    await store.submit('新目标')
    expect(planRunTopologyDefault(store.getState().view)).toBe(false)
    const generated = calls.find(call => call.method === 'POST')!
    expect(generated.body).toMatchObject({operation: 'generate', base_draft_version: 0})
    expect(generated.body).not.toHaveProperty('planning_binding_id')

    const revised = structuredClone(fresh)
    revised.draft!.draft.row_version = 2
    revised.execution = {...revised.execution, digest: 'digest_2', draft_version: 2}
    responses.set(`GET ${path}`, revised)
    await store.submit('修改新目标')
    expect(calls.filter(call => call.method === 'POST')[1]?.body).toMatchObject({
      operation: 'revise', planning_binding_id: 'wplan_new', base_draft_version: 1,
    })
    await expect(store.startExecution()).resolves.toMatchObject({workflow_run_id: 'wrun_new'})
    expect(calls.find(call => call.url.endsWith('/start'))?.body).toMatchObject({
      draft_id: 'wdraft_new', draft_version: 2, execution_digest: 'digest_2',
    })
  })

  it('generates with the objective and replays the same command after a lost response', async () => {
    // No draft yet: both submissions are `generate` and share one retry identity.
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded'))
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan', 'network')
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.submit('重构模块')
    const first = calls.find((call) => call.method === 'POST' && call.url.includes('/task-plan'))!
    expect(first.body).toMatchObject({ task: { objective: '重构模块' }, operation: 'generate' })
    expect(String((first.body as Record<string, unknown>).command_id)).toMatch(/^cmd_task_plan_generate_/)
    expect(store.getState().error).toContain('simulated network failure')

    // The submission outcome is unknown, so the retry reuses the same ID and
    // Core replays the receipt instead of duplicating the operation.
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded'))
    await store.submit('重构模块')
    const posts = calls.filter((call) => call.method === 'POST' && call.url.includes('/task-plan') && !call.url.includes('/operations'))
    expect(String((posts[1]!.body as Record<string, unknown>).command_id)).toBe(String((posts[0]!.body as Record<string, unknown>).command_id))
  })

  it('sends a revise against the current binding after a draft exists', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded', 'valid'))
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan', operationView('running'))
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.submit('改成三个节点')
    const revise = calls.find((call) => call.method === 'POST' && call.url.includes('/task-plan') && !call.url.includes('/operations'))!
    expect(revise.body).toMatchObject({ operation: 'revise', planning_binding_id: 'wplan_a', base_draft_version: 2 })
  })

  it('blocks a second submission while one is generating and cancels only planning', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', {
      ...operationView('succeeded'),
      generation: { planning_operation_id: 'wop_2', status: 'running' },
    })
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/operations/wop_2', operationView('cancelled'))
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    expect(store.generating).toBe(true)
    await store.submit('另一个目标')
    expect(store.getState().error).toContain('已有生成正在进行')
    await store.cancelGeneration()
    expect(calls.some((call) => call.method === 'POST' && call.url.includes('/task-plan/operations/wop_2'))).toBe(true)
    expect(store.getState().notice).toContain('取消')
  })
})

describe('TaskPlanStore node editing', () => {
  it('posts a typed node edit against the current version and records undo', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded', 'valid'))
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/nodes', {
      planning_operation_id: 'wop_edit', workspace_id: 'w', session_id: 's', planning_binding_id: 'wplan_a',
      operation: 'validate', command_id: 'cmd_edit', base_draft_id: 'wdraft_1', base_draft_version: 2,
      status: 'succeeded', result_draft_id: 'wdraft_1', result_draft_version: 3, error_code: null,
      diagnostics: [], cancelled_at: null, cancel_reason: null, row_version: 1, created_at: '', updated_at: '',
    })
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.editNode('replace', { nodeId: 'work', node: { node_id: 'work', title: '工作', task: '执行工作', agent: 'preset:general', responsibility: 'implementation', depends_on: [], completion: ['完成'] } })
    const edit = calls.find((call) => call.method === 'POST' && call.url.includes('/task-plan/nodes'))!
    expect(edit.body).toMatchObject({ binding_id: 'wplan_a', expected_version: 2, action: 'replace' })
    expect(store.undoVersion).toBe(2)
  })

  it('restores two distinct versions, keeps a failed undo, and separates draft histories', async () => {
    const viewPath = 'GET /v1/workspaces/w/sessions/s/task-plan'
    const nodePath = 'POST /v1/workspaces/w/sessions/s/task-plan/nodes'
    const view = operationView('succeeded', 'valid')
    const result = { status: 'succeeded', result_draft_version: 3 }
    responses.set(viewPath, view)
    responses.set(nodePath, result)
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.editNode('dependencies', { nodeId: 'work', dependsOn: ['before'] })
    view.draft!.draft.row_version = 3
    result.result_draft_version = 4
    await store.refresh()
    await store.editNode('dependencies', { nodeId: 'work', dependsOn: [] })
    view.draft!.draft.row_version = 4
    await store.refresh()
    expect(store.undoVersion).toBe(3)

    const otherDraft = structuredClone(view)
    otherDraft.draft!.draft.draft_id = 'wdraft_other'
    otherDraft.binding!.current_draft_id = 'wdraft_other'
    responses.set(viewPath, otherDraft)
    await store.refresh()
    expect(store.undoVersion).toBeNull()

    responses.set(viewPath, view)
    responses.set(nodePath, 'conflict409')
    await store.refresh()
    await store.undoEdit()
    expect(store.undoVersion).toBe(3)
    responses.set(nodePath, result)
    await store.undoEdit()
    view.draft!.draft.row_version = 5
    await store.refresh()
    expect(store.undoVersion).toBe(2)
    await store.undoEdit()
    expect(store.undoVersion).toBeNull()
    expect(calls.filter(call => (call.body as {action?: string} | null)?.action === 'restore')
      .map(call => (call.body as {restore_version: number}).restore_version)).toEqual([3, 3, 2])
  })

  it.each(['success', 'failure'] as const)('ignores a stale %s while the next lifecycle is busy', async (outcome) => {
    const { api } = client()
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded'))
    let finishOld!: (value: ReturnType<typeof operationView>['operations'][number]) => void
    let failOld!: (error: Error) => void
    const old = new Promise<ReturnType<typeof operationView>['operations'][number]>((resolve, reject) => {
      finishOld = resolve
      failOld = reject
    })
    let finishCurrent!: typeof finishOld
    const current = new Promise<ReturnType<typeof operationView>['operations'][number]>(resolve => {
      finishCurrent = resolve
    })
    const send = vi.spyOn(api, 'taskPlanGenerate').mockReturnValueOnce(old).mockReturnValueOnce(current)
    const store = new TaskPlanStore(api, 'w', 's')
    const inFlight = store.submit('旧目标')
    store.stop()
    await store.start()
    const next = store.submit('新目标')
    await store.submit('重复提交')
    expect(send).toHaveBeenCalledTimes(2)

    const operation = operationView('succeeded').operations[0]!
    if (outcome === 'success') finishOld(operation)
    else failOld(new Error('已经切换会话的请求失败'))
    await inFlight
    expect(store.getState().busy).toBe(true)
    expect(store.getState().error).toBeNull()
    finishCurrent(operation)
    await next
    expect(store.getState().busy).toBe(false)
    store.stop()
  })

  it('surfaces a version conflict, refreshes, and offers no undo for failed edits', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded', 'valid'))
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/nodes', 'conflict409')
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.editNode('remove', { nodeId: 'work' })
    expect(store.getState().error).toContain('请重试')
    expect(store.undoVersion).toBeNull()
    const views = calls.filter((call) => call.method === 'GET' && call.url.includes('/task-plan') && !call.url.includes('events'))
    expect(views.length).toBeGreaterThanOrEqual(2)
  })

  it('edits the final delivery through the full-source endpoint and undoes via restore', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded', 'valid'))
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/edit', {
      planning_operation_id: 'wop_del', workspace_id: 'w', session_id: 's', planning_binding_id: 'wplan_a',
      operation: 'validate', command_id: 'cmd_del', base_draft_id: 'wdraft_1', base_draft_version: 2,
      status: 'succeeded', result_draft_id: 'wdraft_1', result_draft_version: 3, error_code: null,
      diagnostics: [], cancelled_at: null, cancel_reason: null, row_version: 1, created_at: '', updated_at: '',
    })
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/nodes', {
      planning_operation_id: 'wop_undo', workspace_id: 'w', session_id: 's', planning_binding_id: 'wplan_a',
      operation: 'validate', command_id: 'cmd_undo', base_draft_id: 'wdraft_1', base_draft_version: 3,
      status: 'succeeded', result_draft_id: 'wdraft_1', result_draft_version: 4, error_code: null,
      diagnostics: [], cancelled_at: null, cancel_reason: null, row_version: 1, created_at: '', updated_at: '',
    })
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.editDeliveries([{ node_id: 'work', output_slot: 'result' }])
    const delivery = calls.find((call) => call.method === 'POST' && call.url.includes('/task-plan/edit'))!
    expect((delivery.body as { source: { required_outputs: unknown[] } }).source.required_outputs).toEqual([{ node_id: 'work', output_slot: 'result' }])
    expect(store.undoVersion).toBe(2)
    await store.undoEdit()
    const restore = calls.filter((call) => call.method === 'POST' && call.url.includes('/task-plan/nodes')).at(-1)!
    expect(restore.body).toMatchObject({ action: 'restore', restore_version: 2, expected_version: 2 })
  })
})

describe('TaskPlanStore explicit start and control', () => {
  function readyView() {
    const value = operationView('succeeded', 'valid')
    value.execution = {
      allowed: true, digest: 'd'.repeat(64), draft_id: 'wdraft_1', draft_version: 2, blockers: [],
      frozen_selections: [],
    }
    return value
  }

  it('starts with the exact draft version and digest, replaying one command on retry', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', readyView())
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/start', 'network')
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.startExecution()
    expect(store.getState().error).toContain('network failure')
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/start', {
      run: { workflow_run_id: 'wrun_1', status: 'running', result_status: null, lineage_root_run_id: null, origin: 'initial', active_node_ids: [], nodes: [] },
      receipt: {}, replayed: false,
    })
    await store.startExecution()
    const starts = calls.filter((call) => call.method === 'POST' && call.url.includes('/task-plan/start'))
    expect(starts).toHaveLength(2)
    expect(String((starts[0]!.body as Record<string, unknown>).command_id)).toBe(String((starts[1]!.body as Record<string, unknown>).command_id))
    expect(starts[0]!.body).toMatchObject({ draft_id: 'wdraft_1', draft_version: 2, execution_digest: 'd'.repeat(64), action_source: 'button' })
  })

  it('pauses with the visible run version and replays the same command', async () => {
    const value = readyView()
    value.run = {
      workflow_run_id: 'wrun_1', status: 'running', result_status: null, pause_requested: false,
      row_version: 3, lineage_root_run_id: 'wrun_1', origin: 'initial', active_node_ids: ['work'],
      nodes: [{ node_id: 'work', status: 'running' }],
    }
    value.allowed_actions = ['pause', 'change', 'cancel']
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', value)
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/pause', 'network')
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.pause(value.run)
    expect(store.getState().error).toContain('network failure')
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/pause', {
      run: { ...value.run, status: 'draining', pause_requested: true },
      replayed: false, receipt: {},
    })
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', {
      ...value, run: { ...value.run, workflow_run_id: 'wrun_successor' },
    })
    await store.refresh()
    await store.pause(value.run)
    const pauses = calls.filter((call) => call.method === 'POST' && call.url.includes('/task-plan/pause'))
    expect(pauses).toHaveLength(2)
    expect(pauses[0]!.body).toMatchObject({ session_id: 's', workflow_run_id: 'wrun_1', expected_row_version: 3 })
    expect(String((pauses[0]!.body as Record<string, unknown>).command_id)).toBe(
      String((pauses[1]!.body as Record<string, unknown>).command_id),
    )
  })

  it('prepares a change binding from the paused parent run', async () => {
    const value = readyView()
    value.run = {
      workflow_run_id: 'wrun_1', status: 'paused', result_status: null, pause_requested: true,
      row_version: 4, workflow_revision_id: 'wrev_1', lineage_root_run_id: 'wrun_1', origin: 'initial',
      active_node_ids: [], nodes: [{ node_id: 'work', status: 'completed' }],
    }
    value.allowed_actions = ['change']
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', value)
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/change', {
      run: value.run, binding: { ...value.binding, mode: 'change', parent_run_id: 'wrun_1' },
      replayed: false, receipt: {},
    })
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.prepareChange(value.run)
    const change = calls.find((call) => call.method === 'POST' && call.url.includes('/task-plan/change'))!
    expect(change.body).toMatchObject({
      session_id: 's', action_source: 'button', workflow_run_id: 'wrun_1', expected_row_version: 4,
    })
    expect(store.getState().notice).toContain('修改')
  })

  function changeView(stable: boolean) {
    const value = readyView()
    value.binding = { ...value.binding!, mode: 'change', parent_run_id: 'wrun_1', parent_revision_id: 'wrev_1' }
    value.run = {
      workflow_run_id: 'wrun_1', status: stable ? 'paused' : 'draining', result_status: null,
      pause_requested: true, row_version: 5, workflow_revision_id: 'wrev_1',
      lineage_root_run_id: 'wrun_1', origin: 'initial', active_node_ids: stable ? [] : ['audit'],
      nodes: [{ node_id: 'build', status: 'completed' }, { node_id: 'audit', status: stable ? 'queued' : 'running' }],
    }
    value.candidate = {
      parent_run_id: 'wrun_1', base_revision_id: 'wrev_1', expected_parent_row_version: 5,
      past_node_ids: ['build'], added_node_ids: [], removed_node_ids: [],
      source_hash: 'a'.repeat(64), settings_digest: 's'.repeat(64), stable,
      digest: 'c'.repeat(64),
    }
    value.allowed_actions = ['save_candidate', 'accept_change', 'reject_change', 'resume']
    return value
  }

  it('saves a candidate without treating it as a handoff', async () => {
    const value = changeView(true)
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', value)
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/apply-change', {
      run: value.run, child: null, decision: 'save_candidate', replayed: false, receipt: {},
    })
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.applyChange('save_candidate')
    expect(store.getState().notice).toContain('修改已保存')
    const apply = calls.find((call) => call.method === 'POST' && call.url.includes('/apply-change'))!
    expect(apply.body).toMatchObject({
      decision: 'save_candidate', candidate_digest: 'c'.repeat(64), expected_parent_row_version: 5,
    })
  })

  it('refuses accept while the parent is still draining', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', changeView(false))
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.applyChange('accept_change')
    expect(store.getState().error).toContain('暂停完成后可应用修改')
    expect(calls.some((call) => call.method === 'POST' && call.url.includes('/apply-change'))).toBe(false)
  })

  it('resumes the original paused run', async () => {
    const value = changeView(true)
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', value)
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/resume', 'network')
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.resumeRun(value.run)
    expect(store.getState().error).toContain('network failure')
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/resume', {
      run: { ...value.run, status: 'running', pause_requested: false }, replayed: true, receipt: {},
    })
    await store.resumeRun(value.run)
    expect(store.getState().notice).toContain('已继续原计划')
    const resumes = calls.filter((call) => call.method === 'POST' && call.url.includes('/task-plan/resume'))
    expect(resumes).toHaveLength(2)
    expect(resumes[0]!.body).toMatchObject({ session_id: 's', workflow_run_id: 'wrun_1', expected_row_version: 5 })
    expect(resumes[1]!.body).toEqual(resumes[0]!.body)
  })

  it('sends the terminal run and version shown when the repair action was chosen', async () => {
    const value = readyView()
    value.run = {
      workflow_run_id: 'wrun_1', status: 'completed', result_status: 'needs_revision',
      pause_requested: false, row_version: 8, lineage_root_run_id: 'wrun_1', origin: 'initial',
      active_node_ids: [], nodes: [{ node_id: 'build', status: 'completed' }, { node_id: 'audit', status: 'completed' }],
    }
    value.allowed_actions = ['repair']
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', {
      ...value, run: {...value.run, workflow_run_id: 'wrun_newer', row_version: 9},
    })
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/repair', {
      run: value.run,
      binding: { ...value.binding!, mode: 'repair', parent_run_id: 'wrun_1' },
      replayed: false, receipt: {},
    })
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.prepareRepair(value.run)
    expect(store.getState().notice).toContain('修复计划已生成')
    const repair = calls.find((call) => call.method === 'POST' && call.url.includes('/task-plan/repair'))!
    expect(repair.body).toMatchObject({
      session_id: 's', action_source: 'button', workflow_run_id: 'wrun_1', expected_row_version: 8,
    })
  })
})

describe('TaskPlanStore refresh semantics and shared unsaved state', () => {
  it('runs a forced refresh after a command even while a poll refresh is in flight', async () => {
    let views = 0
    const api = new ApiClient({
      baseUrl: '', token: 'test',
      fetchImpl: async (url, init) => {
        if (init?.method === 'GET' && String(url).includes('/task-plan')) {
          views += 1
          await new Promise((resolve) => setTimeout(resolve, 5))
          return new Response(JSON.stringify(operationView('succeeded', 'valid')), { status: 200 })
        }
        return new Response(JSON.stringify({ error: { code: 'not_found', message: 'missing' } }), { status: 404 })
      },
    })
    const store = new TaskPlanStore(api, 'w', 's')
    const poll = store.refresh()
    store.refresh() // collapses into the in-flight poll fetch
    await store.refresh(undefined, true) // forced: post-command fetch must not be skipped
    await poll
    expect(views).toBe(2)
  })

  it('posts the dedicated dependencies action with the full parent set', async () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded', 'valid'))
    responses.set('POST /v1/workspaces/w/sessions/s/task-plan/nodes', {
      planning_operation_id: 'wop_dep', workspace_id: 'w', session_id: 's', planning_binding_id: 'wplan_a',
      operation: 'validate', command_id: 'cmd_dep', base_draft_id: 'wdraft_1', base_draft_version: 2,
      status: 'succeeded', result_draft_id: 'wdraft_1', result_draft_version: 3, error_code: null,
      diagnostics: [], cancelled_at: null, cancel_reason: null, row_version: 1, created_at: '', updated_at: '',
    })
    const { api, calls } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    await store.refresh()
    await store.editNode('dependencies', { nodeId: 'work', dependsOn: ['prep', 'prep'] })
    const edit = calls.find((call) => call.method === 'POST' && call.url.includes('/task-plan/nodes'))!
    // The store forwards verbatim; server-side sorted(set(...)) dedupes.
    expect(edit.body).toMatchObject({ action: 'dependencies', node_id: 'work', depends_on: ['prep', 'prep'], expected_version: 2 })
  })

  it('exposes the plan-level unsaved registry for the chat start guard', () => {
    responses.set('GET /v1/workspaces/w/sessions/s/task-plan', operationView('succeeded', 'valid'))
    const { api } = client()
    const store = new TaskPlanStore(api, 'w', 's')
    expect(store.hasUnsavedEdits).toBe(false)
    store.setUnsavedNodes(['node_1', 'node_2'])
    expect(store.hasUnsavedEdits).toBe(true)
    store.setUnsavedNodes([])
    expect(store.hasUnsavedEdits).toBe(false)
  })
})


it('suspends plan polling in the background and reconciles once on return', async () => {
  vi.useFakeTimers()
  const visibility = new EventTarget() as EventTarget & {hidden: boolean}
  visibility.hidden = false
  vi.stubGlobal('document', visibility)
  const {api, calls} = client()
  const store = new TaskPlanStore(api, 'w', 's')
  try {
    await store.start()
    visibility.hidden = true
    visibility.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(120_000)
    expect(calls).toHaveLength(1)
    visibility.hidden = false
    visibility.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(0)
    expect(calls).toHaveLength(2)
    expect(calls.every(call => (call.method ?? 'GET') === 'GET')).toBe(true)
  } finally {store.stop(); vi.unstubAllGlobals(); vi.useRealTimers()}
})

it('uses one slow snapshot poll to recover silently missed plan notifications', async () => {
  vi.useFakeTimers()
  const {api} = client()
  const view = vi.spyOn(api, 'taskPlanView')
  const events = vi.spyOn(api, 'taskPlanEvents')
  const store = new TaskPlanStore(api, 'w', 's')
  try {
    await store.start()
    await vi.advanceTimersByTimeAsync(89_999)
    expect(view).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(view).toHaveBeenCalledTimes(2)
    expect(events).not.toHaveBeenCalled()
  } finally {store.stop(); vi.useRealTimers()}
})

it('refetches workbench targets on syncExternal when summary_revision changes for queue pause and continue', async () => {
  const baseView = operationView('succeeded')
  let summaryRevision = 'rev_queue_1'
  let targets: import('../api/types').ControlTargetWire[] = []
  let workbenchReads = 0
  let summaryReads = 0
  const api = new ApiClient({
    baseUrl: '',
    token: 'test',
    fetchImpl: async (url) => {
      const target = String(url)
      if (target.endsWith('/task-plan/summary')) {
        summaryReads += 1
        return new Response(JSON.stringify({ revision: summaryRevision }), { status: 200 })
      }
      if (target.endsWith('/task-plan?view=workbench')) {
        workbenchReads += 1
        return new Response(
          JSON.stringify({ ...baseView, summary_revision: summaryRevision, control_targets: targets }),
          { status: 200 },
        )
      }
      return new Response(JSON.stringify({ error: { code: 'not_found', message: 'missing' } }), { status: 404 })
    },
  })
  const store = new TaskPlanStore(api, 'w', 's')
  try {
    await store.start()
    expect(workbenchReads).toBe(1)
    expect(store.getState().view?.control_targets).toEqual([])

    // Unchanged summary revision reuses cached workbench view.
    await store.syncExternal()
    expect(summaryReads).toBe(1)
    expect(workbenchReads).toBe(1)

    // External pause bumps summary revision -> workbench refetches and exposes queue target.
    summaryRevision = 'rev_queue_2'
    targets = [{ kind: 'queue', id: 's', version: 2, status: 'paused' }]
    await store.syncExternal()
    expect(summaryReads).toBe(2)
    expect(workbenchReads).toBe(2)
    expect(store.getState().view?.control_targets).toEqual(targets)

    // External continue bumps summary revision -> workbench refetches and removes queue target.
    summaryRevision = 'rev_queue_3'
    targets = []
    await store.syncExternal()
    expect(summaryReads).toBe(3)
    expect(workbenchReads).toBe(3)
    expect(store.getState().view?.control_targets).toEqual([])
  } finally {
    store.stop()
  }
})
