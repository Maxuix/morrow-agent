// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, type ApiClient } from '../api/client'
import type {
  FutureGraphPatchWire,
  NodeViewWire,
  PatchApplyResultWire,
  PatchValidationWire,
  ReplanViewWire,
  RunViewWire,
  TaskPlanViewWire,
  WorkflowRunWire,
} from '../api/types'
import { RunControls } from './RunControls'
import { TaskPlanStore } from '../state/taskPlan'
import { NavigationStore } from '../state/navigation'
import { PlanReviewWorkspace, RunPlanReadError } from './PlanReviewWorkspace'
import { WORKFLOW_EDITOR_FIXTURE, THREE_STEP_SOURCE } from '../test/fixtures/workflowEditor'

const initialMatrix = globalThis.DOMMatrixReadOnly
beforeEach(() => {
  if (!initialMatrix) vi.stubGlobal('DOMMatrixReadOnly', class { m22 = 1 })
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

globalThis.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver

function makeRun(overrides: Partial<WorkflowRunWire> = {}): WorkflowRunWire {
  return {
    workflow_run_id: 'wrun_parent',
    workflow_revision_id: 'wrev_parent',
    root_task_run_id: 'task_parent',
    status: 'paused',
    row_version: 7,
    started_at: null,
    completed_at: null,
    budget_snapshot: THREE_STEP_SOURCE.default_budget,
    admission_deadline_at: null,
    input_artifacts: [],
    result_status: null,
    pending_terminal_intent: null,
    pause_requested: true,
    run_relation: 'initial',
    lineage_budget_root_run_id: null,
    parent_run_id: null,
    superseded_reason: null,
    ...overrides,
  }
}

function makeNodeView(nodeId: string, status: NodeViewWire['node']['status']): NodeViewWire {
  return {
    node: {
      node_run_id: `nrun_${nodeId}`,
      workflow_run_id: 'wrun_parent',
      node_id: nodeId,
      status,
      attempt: 1,
      row_version: 1,
      started_at: null,
      completed_at: null,
      conversation_session_id: null,
      leaf_task_run_id: null,
      agent_run_id: null,
      effective_node_generation_request_cap: null,
    },
    output_bindings: [],
    artifacts: [],
    approval_pending: false,
    agent_generation_request_count: 0,
  }
}

function makeView(statuses: NodeViewWire['node']['status'][] = ['completed', 'queued', 'queued']): RunViewWire {
  const revision = {
    ...THREE_STEP_SOURCE,
    budget: THREE_STEP_SOURCE.default_budget,
  } as Record<string, unknown>
  return {
    run: makeRun(),
    revision,
    nodes: THREE_STEP_SOURCE.nodes.map((node, index) => makeNodeView(node.node_id, statuses[index] ?? 'queued')),
    input_artifacts: [],
    agent_generation_request_count: 0,
    lineage_agent_generation_request_count: 0,
    inherited_artifacts: [],
    effective_outputs: [],
    usage_availability: 'available',
    terminal_outcome: null,
    actionable_status: null,
    pre_run_summary: {
      node_count: THREE_STEP_SOURCE.nodes.length,
      models: ['fixture/deterministic'],
      providers: ['fixture'],
      max_agent_generation_requests: null,
      default_node_max_agent_generation_requests: null,
      admission_timeout_seconds: null,
      max_concurrency: 1,
      writer_node_ids: ['implement'],
    },
  }
}

function clientWith(
  validatePatch: (patch: FutureGraphPatchWire) => Promise<PatchValidationWire>,
  applyPatch: ApiClient['applyPatch'],
  getRunView?: (runId: string) => Promise<RunViewWire>,
) {
  return {
    listAgentDefinitions: vi.fn(async () => WORKFLOW_EDITOR_FIXTURE.agents),
    editorCatalogs: vi.fn(async () => ({
      providers: [], active_model: null, skills: [], tools: [], contracts: WORKFLOW_EDITOR_FIXTURE.contracts,
    })),
    validatePatch: vi.fn(validatePatch),
    applyPatch: vi.fn(applyPatch),
    ...(getRunView ? { getRunView: vi.fn(getRunView) } : {}),
  } as unknown as ApiClient
}

function flush(times = 3): Promise<void> {
  let chain = Promise.resolve()
  for (let index = 0; index < times; index += 1) {
    chain = chain.then(() => new Promise<void>(resolve => setTimeout(resolve, 0)))
  }
  return chain
}

const validPreview: PatchValidationWire = {
  valid: true,
  diagnostics: [],
  past_node_ids: ['research'],
  execution_node_ids: ['implement', 'review'],
  diff: {
    added_node_ids: [], removed_node_ids: [], changed_node_ids: ['implement'],
    added_edges: [], removed_edges: [], required_outputs_changed: false, budget_changed: false,
  },
  risk: { level: 'elevated', reasons: ['writer_order_changed'] },
}

const applied: PatchApplyResultWire = {
  workflow_patch_id: 'wpatch_1',
  workflow_revision_id: 'wrev_child',
  parent_run: makeRun({ status: 'superseded', superseded_reason: 'continued_by_patch' }),
  child_run: makeRun({ workflow_run_id: 'wrun_child', status: 'running' }),
  driving: true,
}

describe('Run plan review', () => {
  it('keeps admitted history locked while queued nodes remain editable', async () => {
    const client = clientWith(vi.fn(async () => validPreview), vi.fn(async () => applied))
    render(<PlanReviewWorkspace client={client} run={makeRun()} view={makeView()} workspaceId="ws_fixture" onClose={vi.fn()} />)

    expect(await screen.findByText('已暂停，可编辑后续步骤')).toBeTruthy()
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).disabled).toBe(true)
    fireEvent.click(screen.getByTestId('rf__node-implement').querySelector('.workflow-node-card')!)
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).disabled).toBe(false)
  })

  it('requires preview risk acknowledgement before applying the same patch identity', async () => {
    const validate = vi.fn(async (_patch: unknown) => validPreview)
    const apply = vi.fn(async (_patch: unknown) => applied)
    const client = clientWith(validate, apply)
    render(<PlanReviewWorkspace client={client} run={makeRun()} view={makeView()} workspaceId="ws_fixture" onClose={vi.fn()} />)

    fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
    await screen.findByText('需确认的风险')
    const applyButton = screen.getByRole('button', { name: '应用调整并继续执行' }) as HTMLButtonElement
    expect(applyButton.disabled).toBe(true)
    fireEvent.click(screen.getByRole('checkbox', { name: '我已知晓上述风险' }))
    expect(applyButton.disabled).toBe(false)
    fireEvent.click(applyButton)
    await screen.findByRole('button', { name: '返回观察' })

    expect(validate).toHaveBeenCalledTimes(1)
    expect(apply).toHaveBeenCalledTimes(1)
    expect((validate.mock.calls[0]?.[0] as { workflow_patch_id: string }).workflow_patch_id)
      .toBe((apply.mock.calls[0]?.[0] as { workflow_patch_id: string }).workflow_patch_id)
  })

  it('reuses an uncertain patch command and rotates it after a definitive rejection', async () => {
    const preview = {...validPreview, risk: null}
    const apply = vi.fn<ApiClient['applyPatch']>()
      .mockRejectedValueOnce(new ApiError(0, 'network_error', '连接中断'))
      .mockRejectedValueOnce(new ApiError(400, 'invalid', '补丁被拒绝'))
      .mockResolvedValueOnce(applied)
    const client = clientWith(async () => preview, apply)
    render(<PlanReviewWorkspace client={client} run={makeRun()} view={makeView()} workspaceId="ws_fixture" onClose={vi.fn()} />)

    fireEvent.click(await screen.findByRole('button', {name: '预览后续步骤调整'}))
    const applyButton = await screen.findByRole('button', {name: '应用调整并继续执行'})
    fireEvent.click(applyButton)
    await screen.findByText('连接中断')
    fireEvent.click(applyButton)
    await screen.findByText('补丁被拒绝')
    expect(apply.mock.calls[0]).toEqual(apply.mock.calls[1])
    fireEvent.click(applyButton)
    await screen.findByRole('button', {name: '返回观察'})
    expect(apply.mock.calls[2]?.[1]).not.toBe(apply.mock.calls[1]?.[1])
  })

  it('uses one review surface for manual changes and a versioned chat draft', async () => {
    const view = makeView()
    const candidate = {
      parent_run_id: view.run.workflow_run_id, expected_parent_row_version: view.run.row_version,
      past_node_ids: ['research'], digest: 'a'.repeat(64), stable: false, handoff_wait: 'suspended_node',
    }
    let plan = { binding: null, draft: null, run: view.run, allowed_actions: ['change'] } as unknown as TaskPlanViewWire
    const applyChange = vi.fn(async () => ({}))
    const prepareChange = vi.fn(async () => {
      plan = {
        ...plan,
        allowed_actions: ['save_candidate', 'accept_change', 'reject_change'],
        binding: {
          planning_binding_id: 'wplan_change', mode: 'change', status: 'active',
          parent_run_id: view.run.workflow_run_id,
        },
        draft: WORKFLOW_EDITOR_FIXTURE.drafts.normal,
        version: null,
        control: { state: 'paused' },
        candidate,
        execution: { allowed: true, blockers: [], frozen_selections: [] },
      } as unknown as TaskPlanViewWire
      return {}
    })
    const client = Object.assign(clientWith(async () => validPreview, async () => applied), {
      taskPlanView: async () => plan,
      taskPlanChange: prepareChange,
      taskPlanApplyChange: applyChange,
    })
    const store = new TaskPlanStore(client, 'ws_fixture', 'ses_root')
    await store.refresh(undefined, true)
    render(<PlanReviewWorkspace client={client} run={view.run} view={view}
      workspaceId="ws_fixture" planStore={store} onClose={vi.fn()} />)

    fireEvent.click(screen.getByRole('button', { name: '在对话中起草修改' }))
    const accept = await screen.findByRole<HTMLButtonElement>('button', { name: '采纳并继续' })
    expect(prepareChange.mock.calls).toHaveLength(1)
    expect(accept.disabled).toBe(true)
    expect(screen.getByText('当前步骤还有挂起的执行段。完成该步骤后可采纳修改。')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '预览后续步骤调整' })).toBeNull()
    expect(screen.getAllByTestId('workflow-graph-canvas')).toHaveLength(1)
    expect(applyChange).not.toHaveBeenCalled()

    plan = {...plan, candidate: {...plan.candidate!, stable: true, handoff_wait: null},
      execution: {...plan.execution!, allowed: false, blockers: ['invalid_draft']}}
    await act(async () => store.refresh(undefined, true))
    expect(accept.disabled).toBe(true)
    fireEvent.click(accept)
    expect(applyChange).not.toHaveBeenCalled()
    plan = {...plan, execution: {...plan.execution!, allowed: true, blockers: []}}
    await act(async () => store.refresh(undefined, true))
    expect(accept.disabled).toBe(false)
    fireEvent.click(accept)
    await waitFor(() => expect(applyChange).toHaveBeenCalledWith('ws_fixture', 'ses_root', expect.objectContaining({
      candidate_digest: candidate.digest, expected_parent_row_version: view.run.row_version,
    })))

    fireEvent.click(screen.getByRole('button', { name: '查看运行图' }))
    expect(await screen.findByRole('button', { name: '打开已起草的修改' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '预览后续步骤调整' })).toBeNull()
  })

  it('opens a paused change draft when the plan store loads after a cold bookmark', async () => {
    const view = makeView()
    const plan = {
      run: view.run,
      binding: {mode: 'change', status: 'active', parent_run_id: view.run.workflow_run_id},
      draft: WORKFLOW_EDITOR_FIXTURE.drafts.normal,
      version: null, control: {state: 'paused'}, execution: {blockers: []},
      candidate: null, allowed_actions: [],
    } as unknown as TaskPlanViewWire
    const client = Object.assign(clientWith(async () => validPreview, async () => applied), {
      taskPlanView: async () => plan,
    })
    const store = new TaskPlanStore(client, 'ws_fixture', 'ses_root')
    render(<PlanReviewWorkspace client={client} run={view.run} view={view}
      workspaceId="ws_fixture" planStore={store} onClose={vi.fn()} />)
    expect(await screen.findByRole('button', {name: '预览后续步骤调整'})).toBeTruthy()
    await act(async () => store.refresh(undefined, true))
    expect(await screen.findByTestId('plan-review-workspace')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', {name: '查看运行图'}))
    await screen.findByRole('button', {name: '打开已起草的修改'})
    await act(async () => store.refresh(undefined, true))
    expect(screen.queryByTestId('plan-review-workspace')).toBeNull()
  })

  it('locks the form on proposal approval and reloads the parent view', async () => {
    const view = makeView()
    const proposal = {
      proposal: {
        proposal_id: 'rprop_1', row_version: 1, status: 'pending', risk_reasons: [],
        patch: {expected_parent_row_version: view.run.row_version, base_workflow_revision_id: view.run.workflow_revision_id},
      },
      before: THREE_STEP_SOURCE, after: THREE_STEP_SOURCE,
      diff: {changed_node_ids: [], added_node_ids: [], removed_node_ids: []},
    } as unknown as ReplanViewWire
    const accepted = {...proposal, proposal: {...proposal.proposal, status: 'applied' as const}}
    let resolveView!: (latest: RunViewWire) => void
    const getRunView = vi.fn(() => new Promise<RunViewWire>(resolve => { resolveView = resolve }))
    const client = Object.assign(clientWith(async () => validPreview, async () => applied, getRunView), {
      listReplans: vi.fn().mockResolvedValueOnce([proposal]).mockResolvedValueOnce([accepted]),
      decideReplan: vi.fn(async () => accepted),
    })
    render(<PlanReviewWorkspace client={client} run={view.run} view={view} workspaceId="ws_fixture" onClose={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', {name: '预览后续步骤调整'}))
    await screen.findByRole('button', {name: '应用调整并继续执行'})

    const details = screen.getByText('检查计划调整').parentElement as HTMLDetailsElement
    details.open = true
    fireEvent(details, new Event('toggle'))
    await screen.findByRole('button', {name: '批准并应用'})
    expect(screen.queryByRole('region', {name: '流程画布'})).toBeNull()
    fireEvent.click(await screen.findByRole('button', {name: '批准并应用'}))
    await screen.findByText('计划调整已应用，后续步骤将按新计划执行。')
    expect(getRunView).toHaveBeenCalledWith(view.run.workflow_run_id)
    expect(screen.queryByRole('button', {name: '应用调整并继续执行'})).toBeNull()
    await act(async () => resolveView({...view, run: makeRun({status: 'superseded', row_version: 8})}))
    expect(screen.queryByRole('button', {name: '预览后续步骤调整'})).toBeNull()
    expect(screen.queryByText('运行状态已变化，请查看最新状态。')).toBeNull()
  })

  it('disables models that lack credentials and bounds the model selector label', async () => {
    const client = Object.assign(clientWith(async () => validPreview, async () => applied), {
      providerSettings: vi.fn(async () => ({providers: [
        {provider_id: 'unset', credential_status: 'missing', models: [{model_id: 'missing'}]},
        {provider_id: 'ready', credential_status: 'unchecked', models: [{model_id: 'available'}]},
      ]})),
    })
    const view = makeView()
    const nodes = THREE_STEP_SOURCE.nodes.map(node => node.node_id !== 'implement' ? node :
      {...node, task_contract: {...node.task_contract, objective: '长'.repeat(90)}})
    render(<PlanReviewWorkspace client={client} run={view.run} view={{...view, revision: {...view.revision, nodes}}}
      workspaceId="ws_fixture" onClose={vi.fn()} />)
    const models = await screen.findByText('选择后续步骤的模型')
    fireEvent.click(models)
    expect((await screen.findAllByRole<HTMLOptionElement>('option', {name: 'unset/missing（未配置凭证）'}))[0]?.disabled).toBe(true)
    expect(screen.getAllByRole<HTMLOptionElement>('option', {name: 'ready/available'})[0]?.disabled).toBe(false)
    expect(screen.getByText(`implement · ${'长'.repeat(59)}…`)).toBeTruthy()
  })

  it('maps patch diagnostics safely instead of exposing raw exception text', async () => {
    const invalid: PatchValidationWire = {
      ...validPreview,
      valid: false,
      diagnostics: [{
        severity: 'error',
        code: 'future_code',
        message: 'token=sk-live Traceback (most recent call last):\nsecret details',
        node_id: 'implement',
        edge_id: null,
      }],
    }
    const client = clientWith(vi.fn(async () => invalid), vi.fn(async () => applied))
    render(<PlanReviewWorkspace client={client} run={makeRun()} view={makeView()} workspaceId="ws_fixture" onClose={vi.fn()} />)

    fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
    expect((await screen.findAllByText('未识别的检查项')).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/token=已隐藏/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/Traceback|secret details/)).toBeNull()
  })

  it('guards unsaved edits across editor back, sidebar navigation, and browser back, and clears patchContext on discard', async () => {
    window.location.hash = '#/chat'
    const navigation = new NavigationStore('#/chat')
    const stop = navigation.start()
    const validate = vi.fn(async (_patch: FutureGraphPatchWire) => validPreview)
    const apply = vi.fn(async (_patch: FutureGraphPatchWire) => applied)
    let latestRun = makeRun({ row_version: 7 })
    let latestView = makeView()
    const client = clientWith(validate, apply)

    function ShellHarness() {
      const { location, returnTo } = useSyncExternalStore(navigation.subscribe, navigation.getState)
      const [patchContext, setPatchContext] = useState<{
        key: number
        run: WorkflowRunWire
        view: RunViewWire
      } | null>(null)
      const keyRef = useRef(0)
      const prevKindRef = useRef(location.kind)

      useEffect(() => {
        const prev = prevKindRef.current
        prevKindRef.current = location.kind
        if (prev === 'patch' && location.kind !== 'patch') {
          setPatchContext(null)
        } else if (location.kind === 'patch' && patchContext === null) {
          navigation.replace({ kind: 'chat' })
        }
      }, [location.kind, patchContext])

      return (
        <div>
          <button
            type="button"
            onClick={() => {
              keyRef.current += 1
              setPatchContext({ key: keyRef.current, run: latestRun, view: latestView })
              void navigation.navigate(
                { kind: 'patch', runId: latestRun.workflow_run_id },
                { kind: 'chat' },
              )
            }}
          >
            打开补丁编辑
          </button>
          <button
            type="button"
            onClick={() => {
              void navigation.navigate({ kind: 'settings', section: 'providers' }, { kind: 'chat' })
            }}
          >
            侧栏设置
          </button>
          <button
            type="button"
            onClick={() => {
              void navigation.navigate(returnTo ?? { kind: 'chat' })
            }}
          >
            返回对话
          </button>
          {location.kind === 'chat' && <p>对话页面</p>}
          {location.kind === 'settings' && <p>设置页面</p>}
          {location.kind === 'patch' && patchContext !== null && (
            <PlanReviewWorkspace
              key={patchContext.key}
              client={client}
              run={patchContext.run}
              view={patchContext.view}
              workspaceId="ws_fixture"
              registerGuard={navigation.registerDirtyGuard}
              onClose={() => navigation.navigate(returnTo ?? { kind: 'chat' })}
            />
          )}
        </div>
      )
    }

    try {
      render(<ShellHarness />)
      fireEvent.click(screen.getByRole('button', { name: '打开补丁编辑' }))
      await screen.findByRole('heading', { name: '运行计划审阅' })

      // Edit pending node `implement` and preview it.
      fireEvent.click(screen.getByTestId('rf__node-implement').querySelector('.workflow-node-card')!)
      const objective = screen.getByLabelText('任务目标') as HTMLTextAreaElement
      fireEvent.change(objective, { target: { value: 'Updated pending objective' } })
      expect(objective.value).toBe('Updated pending objective')
      fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
      await screen.findByText('校验通过')

      // 1. Editor back -> cancel keeps both edits and preview.
      fireEvent.click(screen.getByRole('button', { name: '返回' }))
      await screen.findByText('放弃未应用的补丁编辑？')
      fireEvent.click(screen.getByRole('button', { name: '留在此页' }))
      await waitFor(() => expect(screen.queryByText('放弃未应用的补丁编辑？')).toBeNull())
      expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('Updated pending objective')
      expect(screen.getByText('校验通过')).toBeTruthy()

      // 2. Sidebar navigation -> cancel keeps edits and preview; confirm clears patchContext.
      fireEvent.click(screen.getByRole('button', { name: '侧栏设置' }))
      await screen.findByText('放弃未应用的补丁编辑？')
      fireEvent.click(screen.getByRole('button', { name: '留在此页' }))
      await waitFor(() => expect(screen.queryByText('放弃未应用的补丁编辑？')).toBeNull())
      expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('Updated pending objective')
      expect(screen.getByText('校验通过')).toBeTruthy()

      fireEvent.click(screen.getByRole('button', { name: '侧栏设置' }))
      await screen.findByText('放弃未应用的补丁编辑？')
      fireEvent.click(screen.getByRole('button', { name: '放弃修改' }))
      await screen.findByText('设置页面')

      // Returning to chat must NOT remount the discarded PatchEditor.
      fireEvent.click(screen.getByRole('button', { name: '返回对话' }))
      await screen.findByText('对话页面')
      expect(screen.queryByRole('heading', { name: '运行计划审阅' })).toBeNull()

      // 3. Reopen after parent row_version advances -> uses new version and guards browser back.
      latestRun = makeRun({ row_version: 9 })
      latestView = { ...makeView(), run: latestRun }
      fireEvent.click(screen.getByRole('button', { name: '打开补丁编辑' }))
      await screen.findByRole('heading', { name: '运行计划审阅' })
      fireEvent.click(screen.getByTestId('rf__node-implement').querySelector('.workflow-node-card')!)
      fireEvent.change(screen.getByLabelText('任务目标'), { target: { value: 'Fresh edit on v9' } })
      fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
      await screen.findByText('校验通过')
      expect(validate.mock.calls[1]?.[0]?.expected_parent_row_version).toBe(9)

      // Browser back -> cancel restores #/review/wrun_parent and preserves edits & preview.
      await act(async () => {
        window.location.hash = '#/chat'
        await flush()
      })
      await screen.findByText('放弃未应用的补丁编辑？')
      fireEvent.click(screen.getByRole('button', { name: '留在此页' }))
      await waitFor(() => expect(window.location.hash).toBe('#/review/wrun_parent'))
      expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('Fresh edit on v9')
      expect(screen.getByText('校验通过')).toBeTruthy()

      // Browser back -> confirm returns to chat and clears patchContext.
      await act(async () => {
        window.location.hash = '#/chat'
        await flush()
      })
      await screen.findByText('放弃未应用的补丁编辑？')
      fireEvent.click(screen.getByRole('button', { name: '放弃修改' }))
      await screen.findByText('对话页面')
      expect(screen.queryByRole('heading', { name: '运行计划审阅' })).toBeNull()
    } finally {
      stop()
      window.location.hash = ''
    }
  })

  it('invalidates stale preview on 409 version conflict, preserves input, reloads baseline, and leaves cleanly after apply', async () => {
    const navigation = new NavigationStore('#/review/wrun_parent')
    const validate = vi.fn(async (_patch: FutureGraphPatchWire) => validPreview)
    let failConflict = true
    const apply = vi.fn(async (_patch: FutureGraphPatchWire) => {
      if (failConflict) {
        throw new ApiError(409, 'conflict', 'patch parent revision conflict')
      }
      return applied
    })
    const latestRun = makeRun({ row_version: 8 })
    const getRunView = vi.fn(async () => ({ ...makeView(), run: latestRun }))
    const onClose = vi.fn()
    const client = clientWith(validate, apply, getRunView)

    render(
      <PlanReviewWorkspace
        client={client}
        run={makeRun({ row_version: 7 })}
        view={makeView()}
        workspaceId="ws_fixture"
        registerGuard={navigation.registerDirtyGuard}
        onClose={onClose}
      />,
    )

    // Edit pending node, preview against v7, attempt apply -> 409 conflict.
    fireEvent.click(screen.getByTestId('rf__node-implement').querySelector('.workflow-node-card')!)
    fireEvent.change(screen.getByLabelText('任务目标'), { target: { value: 'Keep my edits on conflict' } })
    fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
    await screen.findByText('需确认的风险')
    fireEvent.click(screen.getByRole('checkbox', { name: '我已知晓上述风险' }))
    fireEvent.click(screen.getByRole('button', { name: '应用调整并继续执行' }))

    // On 409: user input preserved, old preview invalidated (apply button gone), reload baseline offered.
    await screen.findByRole('button', { name: '重新读取基线' })
    expect(screen.getByRole('alert').textContent).toContain('重新读取基线')
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('Keep my edits on conflict')
    expect(screen.queryByRole('button', { name: '应用调整并继续执行' })).toBeNull()
    expect(navigation.hasDirtyGuards()).toBe(true)

    // Reload baseline fetches v8, preserves user input, re-previews and applies with v8 + same patch id.
    fireEvent.click(screen.getByRole('button', { name: '重新读取基线' }))
    await waitFor(() => expect(getRunView).toHaveBeenCalledWith('wrun_parent'))
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('Keep my edits on conflict')

    failConflict = false
    fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
    await screen.findByText('需确认的风险')
    fireEvent.click(screen.getByRole('checkbox', { name: '我已知晓上述风险' }))
    fireEvent.click(screen.getByRole('button', { name: '应用调整并继续执行' }))
    await screen.findByRole('button', { name: '返回观察' })

    const secondPreviewPatch = validate.mock.calls[1]?.[0]
    const secondApplyPatch = apply.mock.calls[1]?.[0]
    expect(secondPreviewPatch?.expected_parent_row_version).toBe(8)
    expect(secondApplyPatch?.expected_parent_row_version).toBe(8)
    expect(secondPreviewPatch?.workflow_patch_id).toBe(secondApplyPatch?.workflow_patch_id)

    // After successful apply, editor is no longer dirty and closes cleanly without prompting.
    expect(navigation.hasDirtyGuards()).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: '返回' }))
    expect(screen.queryByText('放弃未应用的补丁编辑？')).toBeNull()
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('invalidates an existing preview if parent row_version advances and preserves input on apply failure', async () => {
    const navigation = new NavigationStore('#/review/wrun_parent')
    const validate = vi.fn(async (_patch: FutureGraphPatchWire) => validPreview)
    const apply = vi.fn(async (_patch: FutureGraphPatchWire): Promise<PatchApplyResultWire> => {
      throw new ApiError(400, 'invalid', 'compile error on apply')
    })
    const client = clientWith(validate, apply)
    const runV7 = makeRun({ row_version: 7 })
    const viewV7 = makeView()

    const { rerender } = render(
      <PlanReviewWorkspace
        client={client}
        run={runV7}
        view={viewV7}
        workspaceId="ws_fixture"
        registerGuard={navigation.registerDirtyGuard}
        onClose={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByTestId('rf__node-implement').querySelector('.workflow-node-card')!)
    fireEvent.change(screen.getByLabelText('任务目标'), { target: { value: 'Draft on v7' } })
    fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
    await screen.findByRole('button', { name: '应用调整并继续执行' })

    // Parent run version moves to 8 -> old v7 preview must no longer arm apply.
    const runV8 = makeRun({ row_version: 8 })
    rerender(
      <PlanReviewWorkspace
        client={client}
        run={runV8}
        view={{ ...viewV7, run: runV8 }}
        workspaceId="ws_fixture"
        registerGuard={navigation.registerDirtyGuard}
        onClose={vi.fn()}
      />,
    )
    expect(screen.queryByRole('button', { name: '应用调整并继续执行' })).toBeNull()
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('Draft on v7')

    // Re-preview on v8, fail apply -> input stays preserved and dirty guard stays active.
    fireEvent.click(await screen.findByRole('button', { name: '预览后续步骤调整' }))
    await screen.findByText('需确认的风险')
    fireEvent.click(screen.getByRole('checkbox', { name: '我已知晓上述风险' }))
    fireEvent.click(screen.getByRole('button', { name: '应用调整并继续执行' }))
    await screen.findByText('compile error on apply')
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('Draft on v7')
    expect(navigation.hasDirtyGuards()).toBe(true)
    expect(validate.mock.calls[1]?.[0]?.expected_parent_row_version).toBe(8)
    expect(apply.mock.calls[0]?.[0]?.expected_parent_row_version).toBe(8)
  })

  it('groups paused run steps into completed, next, and adjustable without template toolbar and clarifies resume on confirm', async () => {
    const validate = vi.fn(async () => ({ ...validPreview, risk: null }))
    const apply = vi.fn(async () => applied)
    const client = clientWith(validate, apply)
    render(<PlanReviewWorkspace client={client} run={makeRun()} view={makeView()} workspaceId="ws_fixture" onClose={vi.fn()} />)

    // Template-editor name field should not appear in run review.
    expect(screen.queryByLabelText('工作流名称')).toBeNull()

    const overview = await screen.findByRole('region', { name: '运行步骤概览' })
    expect(overview.textContent).toContain('已完成（只读 · 1）')
    expect(overview.textContent).toContain('下一步（1）')
    expect(overview.textContent).toContain('可调整（后续 · 1）')

    // Preview does not apply or resume.
    fireEvent.click(screen.getByRole('button', { name: '预览后续步骤调整' }))
    await screen.findByText(/仅预览，当前仍保持暂停/)
    expect(apply).not.toHaveBeenCalled()

    // Explicit opt-out keeps paused and does not apply.
    fireEvent.click(screen.getByRole('button', { name: '暂不续跑，继续调整' }))
    expect(apply).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: '应用调整并继续执行' })).toBeNull()
  })

  it('distinguishes missing links, auth/403 codes, and transient read failures while retaining back when passed', async () => {
    const onBack = vi.fn()
    const onRetry = vi.fn()
    const { rerender } = render(
      <RunPlanReadError error={new ApiError(404, 'not_found', 'missing run')} onRetry={onRetry} onBack={onBack} />,
    )
    expect(screen.getByText('运行链接已失效或不存在')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '重试读取' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '返回' }))
    expect(onBack).toHaveBeenCalledTimes(1)

    rerender(
      <RunPlanReadError error={new ApiError(403, 'cross_workspace', 'cross workspace')} onRetry={onRetry} onBack={onBack} />,
    )
    expect(screen.getByText('当前工作区无法查看该运行')).toBeTruthy()
    expect(screen.getByText(/该运行不属于当前工作区/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: '重试读取' })).toBeNull()

    rerender(
      <RunPlanReadError error={new ApiError(403, 'read_only', 'read only')} onRetry={onRetry} onBack={onBack} />,
    )
    expect(screen.getByText('当前无法查看该运行')).toBeTruthy()
    expect(screen.getByText(/核对当前项目或访问权限/)).toBeTruthy()
    expect(screen.queryByText(/不属于当前工作区/)).toBeNull()

    rerender(
      <RunPlanReadError error={new ApiError(401, 'unauthorized', 'denied')} onRetry={onRetry} onBack={onBack} />,
    )
    expect(screen.getByText('当前无权查看该运行')).toBeTruthy()

    rerender(
      <RunPlanReadError error={new ApiError(503, 'unavailable', 'temporarily down')} onRetry={onRetry} onBack={onBack} />,
    )
    expect(screen.getByText('暂时无法读取运行计划')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '重试读取' }))
    expect(onRetry).toHaveBeenCalledTimes(1)

    // Also verifies missing revision fallback inside PlanReviewWorkspace keeps its back action and offers retry when getRunView exists.
    cleanup()
    const getRunView = vi.fn(async () => makeView())
    const client = clientWith(async () => validPreview, async () => applied, getRunView)
    const brokenView = { ...makeView(), revision: {} }
    render(<PlanReviewWorkspace client={client} run={makeRun()} view={brokenView} workspaceId="ws_fixture" onClose={onBack} />)
    expect((await screen.findAllByRole('button', { name: '返回' })).length).toBeGreaterThanOrEqual(1)
    fireEvent.click(screen.getByRole('button', { name: '重试读取' }))
    await screen.findByRole('region', { name: '运行步骤概览' })
    expect(getRunView).toHaveBeenCalledWith('wrun_parent')
  })
})


it('reuses a rerun command after response loss and rotates it for a different request', async () => {
  const run = makeRun({status: 'failed'})
  const rerunRun = vi.fn<ApiClient['rerunRun']>()
    .mockRejectedValueOnce(new ApiError(0, 'network_error', '连接中断'))
    .mockRejectedValueOnce(new ApiError(503, 'busy', '等待服务器'))
    .mockResolvedValueOnce({full: false} as Awaited<ReturnType<ApiClient['rerunRun']>>)
  const client = {rerunRun} as unknown as ApiClient
  render(<RunControls run={run} runView={null} client={client} rootTask={null}/>)
  fireEvent.click(screen.getByText('重跑'))
  fireEvent.click(screen.getByRole('button', {name: '完整重跑'}))
  await screen.findByRole('alert')
  fireEvent.click(screen.getByRole('button', {name: '完整重跑'}))
  await screen.findByText('等待服务器')
  expect(rerunRun.mock.calls[0]).toEqual(rerunRun.mock.calls[1])
  fireEvent.click(screen.getByRole('button', {name: '重跑失败节点'}))
  await screen.findByText('已开始重跑失败节点。')
  expect(rerunRun.mock.calls[2]).toEqual([run.workflow_run_id, false, expect.any(String)])
  expect(rerunRun.mock.calls[2]?.[2]).not.toBe(rerunRun.mock.calls[1]?.[2])
})

it('shows the pending replan badge only on a paused run', () => {
  const client = {} as ApiClient
  const view = {...makeView(), pending_replan_count: 1}
  const {rerender} = render(<RunControls run={view.run} runView={view} client={client} rootTask={null} hasPendingReplan/>)
  expect(screen.getByText('有待审阅的计划调整')).toBeTruthy()
  rerender(<RunControls run={makeRun({status: 'running'})} runView={null} client={client} rootTask={null} hasPendingReplan/>)
  expect(screen.queryByText('有待审阅的计划调整')).toBeNull()
})
