// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { StrictMode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, type ApiClient } from '../api/client'
import type { WorkflowDefinitionSourceWire, WorkflowDraftViewWire } from '../api/types'
import { EditorShell } from './EditorShell'
import { fixtureAgent, fixtureDraft, THREE_STEP_SOURCE, WORKFLOW_EDITOR_FIXTURE } from '../test/fixtures/workflowEditor'

type Guard = { isDirty: () => boolean; confirmLeave: () => Promise<boolean> }

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

globalThis.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver

function mockClient(update?: (source: typeof THREE_STEP_SOURCE, row: number, command: string) => Promise<WorkflowDraftViewWire>) {
  const calls: Array<{ source: typeof THREE_STEP_SOURCE; row: number; command: string }> = []
  const client = {
    workspaceId: 'ws_fixture',
    listAgentDefinitions: async () => WORKFLOW_EDITOR_FIXTURE.agents,
    listWorkflowDefinitions: async () => [],
    listWorkflowDrafts: async () => [WORKFLOW_EDITOR_FIXTURE.drafts.normal],
    editorCatalogs: async () => ({ providers: [], active_model: null, skills: [], tools: [], contracts: WORKFLOW_EDITOR_FIXTURE.contracts }),
    updateWorkflowDraft: async (_draftId: string, source: typeof THREE_STEP_SOURCE, row: number, command: string) => {
      calls.push({ source, row, command })
      return update?.(source, row, command) ?? fixtureDraft(source, { row_version: row + 1, source_hash: 'b'.repeat(64) })
    },
    getWorkflowDraft: async () => WORKFLOW_EDITOR_FIXTURE.drafts.normal,
    createWorkflowDraft: async () => WORKFLOW_EDITOR_FIXTURE.drafts.normal,
    writeWorkflowSource: async () => ({}),
    freezeWorkflowDraft: async () => ({ workflow_draft: WORKFLOW_EDITOR_FIXTURE.drafts.frozen, workflow_revision: { workflow_revision_id: 'wrev_fixture' } }),
    orchestrationPolicies: async () => ({
      global: { revision: 0, policies: [] },
      workspace: { revision: 0, policies: [] },
    }),
    definitionAction: async () => ({}),
    planWorkflow: async () => ({ workflow_draft: null, metadata: null, explanation: { mode: 'direct', reasons: [], starting_point: 'direct', node_count: 1, writing_nodes: [], models: [], budget: { max_agent_generation_requests: null, default_node_max_agent_generation_requests: null, admission_timeout_seconds: null, max_concurrency: 1 }, concurrency: 1, auto_run_eligible: false, auto_run_reason: 'approval_only' }, diagnostics: [] }),
  } as unknown as ApiClient
  return { client, calls }
}

afterEach(() => { cleanup(); sessionStorage.clear(); vi.useRealTimers() })

describe('EditorShell draft wiring', () => {
  it('saves the rendered editor after StrictMode effect cleanup and reactivation', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let resolve!: (value: WorkflowDraftViewWire) => void
    const response = new Promise<WorkflowDraftViewWire>(done => { resolve = done })
    const { client, calls } = mockClient(() => response)
    const registered: { current: Guard | null } = { current: null }
    render(<StrictMode><EditorShell client={client} registerGuard={guard => {
      registered.current = guard
      return () => { registered.current = null }
    }} /></StrictMode>)
    await act(async () => { await Promise.resolve(); await Promise.resolve() })
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    fireEvent.click(within(screen.getByRole('complementary', { name: '工作流目录' })).getByRole('button', { name: /三步交付流程/ }))
    await act(async () => { await Promise.resolve(); await Promise.resolve() })
    fireEvent.change(screen.getByLabelText('任务目标'), { target: { value: 'StrictMode edit' } })
    await act(async () => { vi.advanceTimersByTime(400); await Promise.resolve() })
    expect(calls).toHaveLength(1)
    expect(registered.current?.isDirty()).toBe(true)
    await act(async () => {
      resolve(fixtureDraft(calls[0].source, { row_version: 2, source_hash: 'b'.repeat(64) }))
    })
    expect(registered.current?.isDirty()).toBe(false)
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).value).toBe('StrictMode edit')
  })

  it('edits the rendered draft through the controller and registers one leave guard', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const registered: { current: Guard | null } = { current: null }
    const { client, calls } = mockClient()
    render(<EditorShell client={client} registerGuard={guard => { registered.current = guard; return () => { registered.current = null } }} />)

    await act(async () => { await Promise.resolve(); await Promise.resolve() })
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    fireEvent.click(within(screen.getByRole('complementary', { name: '工作流目录' })).getByRole('button', { name: /三步交付流程/ }))
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve() })
    expect(screen.getByRole('region', { name: '步骤详情' })).toBeTruthy()
    const objective = screen.getByLabelText('任务目标')
    fireEvent.change(objective, { target: { value: '更新后的任务目标' } })
    expect(registered.current?.isDirty()).toBe(true)

    await act(async () => {
      vi.advanceTimersByTime(400)
      await Promise.resolve()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(calls).toHaveLength(1)
    expect(calls[0]?.row).toBe(1)
    expect(calls[0]?.source.nodes.find(node => node.node_id === 'research')?.task_contract.objective).toBe('更新后的任务目标')
    expect(registered.current?.isDirty()).toBe(false)
  })

  it('remembers the selected draft across an editor refresh without storing Source', async () => {
    const { client } = mockClient()
    render(<EditorShell client={client} />)
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    const library = screen.getByRole('complementary', { name: '工作流目录' })
    await within(library).findByText('三步交付流程')
    fireEvent.click(within(library).getByRole('button', { name: /三步交付流程/ }))
    await screen.findByRole('region', { name: '步骤详情' })
    expect(sessionStorage.getItem('morrow.editor.draft.ws_fixture')).toBe('wdraft_three_step')
    expect(sessionStorage.getItem('morrow.editor.source.ws_fixture')).toBeNull()
  })

  it('uses the visible leave dialog and keeps editing when navigation is cancelled', async () => {
    const { client } = mockClient()
    const registered: { current: Guard | null } = { current: null }
    render(<EditorShell client={client} registerGuard={guard => { registered.current = guard; return () => {} }} />)
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    const library = screen.getByRole('complementary', { name: '工作流目录' })
    await within(library).findByText('三步交付流程')
    fireEvent.click(within(library).getByRole('button', { name: /三步交付流程/ }))
    await screen.findByRole('region', { name: '步骤详情' })
    const objective = screen.getByLabelText('任务目标')
    await userEvent.setup().type(objective, '未保存')
    expect(registered.current?.isDirty()).toBe(true)
    const leave = registered.current?.confirmLeave()
    if (leave === undefined) throw new Error('editor leave guard was not registered')
    expect(await screen.findByText('工作流草稿有未保存修改')).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: '继续编辑' }))
    await expect(leave).resolves.toBe(false)
    expect((objective as HTMLTextAreaElement).value).toContain('未保存')
  })

  it('saves a dirty draft before freezing and never starts a run', async () => {
    const { client, calls } = mockClient()
    const events: string[] = []
    const update = client.updateWorkflowDraft
    client.updateWorkflowDraft = async (...args) => {
      events.push('save')
      return update(...args)
    }
    client.freezeWorkflowDraft = async () => {
      events.push('freeze')
      return {
        workflow_draft: WORKFLOW_EDITOR_FIXTURE.drafts.frozen,
        workflow_revision: { workflow_revision_id: 'wrev_fixture' },
      }
    }
    render(<EditorShell client={client} />)
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    const library = screen.getByRole('complementary', { name: '工作流目录' })
    await within(library).findByText('三步交付流程')
    fireEvent.click(within(library).getByRole('button', { name: /三步交付流程/ }))
    await screen.findByRole('region', { name: '步骤详情' })
    fireEvent.change(screen.getByLabelText('任务范围'), { target: { value: '发布前的范围 \n\n中文' } })
    const publish = screen.getByRole('button', { name: '发布模板版本' }) as HTMLButtonElement
    expect(publish.disabled).toBe(false)
    fireEvent.click(publish)
    fireEvent.click(publish)
    await waitFor(() => expect(events).toEqual(['save', 'freeze']))
    expect(calls[0]?.source.nodes[0]?.task_contract.scope).toEqual(['发布前的范围 ', '', '中文'])
    await screen.findByText('已发布')
    expect(screen.getByRole('region', { name: '发布审核' }).textContent).not.toContain('未启动运行')
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).disabled).toBe(true)
  })

  it('flushes multi-line text through the save shortcut and the leave guard', async () => {
    const { client, calls } = mockClient()
    const registered: { current: Guard | null } = { current: null }
    sessionStorage.setItem('morrow.editor.draft.ws_fixture', 'wdraft_three_step')
    render(<EditorShell client={client} registerGuard={guard => {
      registered.current = guard
      return () => { registered.current = null }
    }} />)
    const scope = await screen.findByLabelText('任务范围')
    fireEvent.change(scope, { target: { value: '第一行 \n第二行' } })
    fireEvent.keyDown(scope, { key: 's', metaKey: true })
    await waitFor(() => expect(registered.current?.isDirty()).toBe(false))
    expect(calls[0]?.source.nodes[0]?.task_contract.scope).toEqual(['第一行 ', '第二行'])

    fireEvent.change(screen.getByLabelText('显式限制'), { target: { value: '限制 \n' } })
    expect(registered.current?.isDirty()).toBe(true)
    let leave: Promise<boolean> | undefined
    act(() => { leave = registered.current?.confirmLeave() })
    fireEvent.click(await screen.findByRole('button', { name: '保存后离开' }))
    await expect(leave).resolves.toBe(true)
    expect(calls[1]?.source.nodes[0]?.task_contract.constraints).toEqual(['限制 ', ''])
  })

  it('keeps local input and skips freeze when the pre-publish save fails', async () => {
    const { client } = mockClient()
    const freeze = vi.fn()
    client.updateWorkflowDraft = async () => {
      throw new ApiError(409, 'stale', '服务器版本已变化')
    }
    client.freezeWorkflowDraft = freeze
    render(<EditorShell client={client} />)
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    const library = screen.getByRole('complementary', { name: '工作流目录' })
    await within(library).findByText('三步交付流程')
    fireEvent.click(within(library).getByRole('button', { name: /三步交付流程/ }))
    await screen.findByRole('region', { name: '步骤详情' })
    const objective = screen.getByLabelText('任务目标') as HTMLTextAreaElement
    fireEvent.change(objective, { target: { value: '冲突时仍保留的目标' } })
    fireEvent.click(screen.getByRole('button', { name: '发布模板版本' }))
    await screen.findByText('发布前必须先保存最新修改；本地内容仍保留。')
    expect(freeze).not.toHaveBeenCalled()
    expect(objective.value).toBe('冲突时仍保留的目标')
  })

  it('finds a definition beyond the loaded page and updates it with its own revision', async () => {
    const { client } = mockClient()
    const definition = {
      workflow_definition_id: THREE_STEP_SOURCE.workflow_definition_id,
      origin: 'user' as const, source_revision: 42, revoked: false,
      desired_ahead_of_published: false, source: THREE_STEP_SOURCE, head: null, published_revision: null,
    }
    client.listWorkflowDefinitions = async () => Array.from({length: 100}, (_, index) => ({
      ...definition, workflow_definition_id: `earlier_${index}`,
    }))
    client.getWorkflowDefinition = vi.fn(async () => definition)
    client.writeWorkflowSource = vi.fn(async () => ({}))
    sessionStorage.setItem('morrow.editor.draft.ws_fixture', 'wdraft_three_step')
    render(<EditorShell client={client} />)
    const review = await screen.findByRole('region', { name: '发布审核' })
    fireEvent.click(within(review).getByText('高级操作'))
    fireEvent.click(within(review).getByRole('button', { name: '更新模板配置' }))
    await screen.findByText('模板配置已更新。')
    expect(client.getWorkflowDefinition).toHaveBeenCalledWith(THREE_STEP_SOURCE.workflow_definition_id)
    expect(client.writeWorkflowSource).toHaveBeenCalledWith(THREE_STEP_SOURCE, 42, expect.any(String), false)
  })

  it('uses a fresh failed-publish key after editing and resets the advanced panel per draft', async () => {
    const { client } = mockClient()
    const original = WORKFLOW_EDITOR_FIXTURE.drafts.normal
    const second = fixtureDraft({ ...THREE_STEP_SOURCE, name: '另一草稿' }, { draft_id: 'wdraft_other' })
    client.listWorkflowDrafts = async () => [original, second]
    client.getWorkflowDraft = async (id) => id === second.draft.draft_id ? second : original
    client.freezeWorkflowDraft = vi.fn(async () => {
      throw new ApiError(422, 'invalid', '发布校验未通过')
    })
    sessionStorage.setItem('morrow.editor.draft.ws_fixture', original.draft.draft_id)
    render(<EditorShell client={client} />)
    const review = await screen.findByRole('region', { name: '发布审核' })
    fireEvent.click(within(review).getByText('高级操作'))
    expect(within(review).getByText('高级操作').closest('details')?.open).toBe(true)
    fireEvent.click(within(review).getByRole('button', { name: '发布模板版本' }))
    await screen.findByText('发布校验未通过')
    fireEvent.change(screen.getByLabelText('任务目标'), { target: { value: '修正后重新发布' } })
    fireEvent.click(within(review).getByRole('button', { name: '发布模板版本' }))
    await waitFor(() => expect(client.freezeWorkflowDraft).toHaveBeenCalledTimes(2))
    const [[, , firstKey], [, , nextKey]] = vi.mocked(client.freezeWorkflowDraft).mock.calls
    expect(nextKey).not.toBe(firstKey)
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    fireEvent.click(within(screen.getByRole('complementary', { name: '工作流目录' })).getByRole('button', { name: /另一草稿/ }))
    await waitFor(() => expect((screen.getByLabelText('工作流名称') as HTMLInputElement).value).toBe('另一草稿'))
    expect(within(screen.getByRole('region', { name: '发布审核' })).getByText('高级操作').closest('details')?.open).toBe(false)
  })

  it('creates an editable new draft after a frozen draft without changing the old one', async () => {
    const frozen = structuredClone(WORKFLOW_EDITOR_FIXTURE.drafts.frozen)
    const created = fixtureDraft(frozen.draft.source, {
      draft_id: 'wdraft_clone_fixture',
      row_version: 1,
    })
    const { client } = mockClient()
    const definition = {
      workflow_definition_id: frozen.draft.source.workflow_definition_id,
      origin: 'user' as const, source_revision: 42, revoked: false,
      desired_ahead_of_published: false, source: frozen.draft.source, head: null, published_revision: null,
    }
    client.listWorkflowDefinitions = async () => Array.from({length: 100}, (_, index) => ({
      ...definition, workflow_definition_id: `earlier_${index}`, source_revision: 7,
      source: {...definition.source, name: `Earlier workflow ${index}`},
    }))
    client.getWorkflowDefinition = vi.fn(async () => definition)
    client.listWorkflowDrafts = async () => [frozen]
    client.getWorkflowDraft = async () => frozen
    const requests: Array<{ source: WorkflowDefinitionSourceWire; revision: number; command: string; draftId: string }> = []
    client.createWorkflowDraft = async (source, revision, command, draftId) => {
      requests.push({ source, revision, command, draftId })
      return created
    }
    render(<EditorShell client={client} />)
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    const library = screen.getByRole('complementary', { name: '工作流目录' })
    await within(library).findByText('三步交付流程')
    fireEvent.click(within(library).getByRole('button', { name: /三步交付流程/ }))
    await screen.findByRole('button', { name: '创建新草稿继续编辑' })
    fireEvent.click(screen.getByRole('button', { name: '创建新草稿继续编辑' }))
    await screen.findByText('新草稿已创建。')
    expect(requests[0]?.draftId).toMatch(/^wdraft_/)
    expect(requests[0]?.source.workflow_definition_id).toBe('three_step')
    expect(requests[0]?.revision).toBe(42)
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).disabled).toBe(false)
    expect(screen.getByRole('button', { name: '发布模板版本' })).toBeTruthy()
  })

  it('opens a template without writing and creates a fresh draft only when editing', async () => {
    const { client } = mockClient()
    const published = {
      workflow_definition_id: THREE_STEP_SOURCE.workflow_definition_id,
      origin: 'user', source: {...THREE_STEP_SOURCE, name: '可复用的交付流程'},
      source_revision: 42, head: null, published_revision: null, revoked: false, desired_ahead_of_published: true,
    } as const
    const create = vi.fn(async (_source, _revision, _command, id) =>
      fixtureDraft(published.source, { draft_id: id }))
    client.listWorkflowDefinitions = async () => [published]
    client.createWorkflowDraft = create
    render(<EditorShell client={client} />)
    const catalog = screen.getByRole('region', { name: '可用模板与最近草稿' })
    fireEvent.click(await within(catalog).findByRole('button', { name: /可复用的交付流程/ }))

    expect(await screen.findByRole('heading', { name: '可复用的交付流程' })).toBeTruthy()
    expect(create).not.toHaveBeenCalled()
    expect(sessionStorage.getItem('morrow.editor.draft.ws_fixture')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '编辑模板' }))
    await screen.findByText('新草稿已创建。')

    expect(create).toHaveBeenCalledTimes(1)
    expect(create).toHaveBeenCalledWith(expect.objectContaining({
      workflow_definition_id: published.workflow_definition_id,
      name: published.source.name,
    }), 42, expect.any(String), expect.stringMatching(/^wdraft_/))
    expect(sessionStorage.getItem('morrow.editor.draft.ws_fixture')).toBe(create.mock.calls[0][3])
    expect((screen.getByLabelText('任务目标') as HTMLTextAreaElement).disabled).toBe(false)
  })

  it('reads back the exact draft identity once when new-draft creation has an unknown result', async () => {
    const frozen = structuredClone(WORKFLOW_EDITOR_FIXTURE.drafts.frozen)
    const { client } = mockClient()
    client.listWorkflowDrafts = async () => [frozen]
    let cloneId = ''
    const readback = fixtureDraft(frozen.draft.source, { draft_id: 'wdraft_readback' })
    client.createWorkflowDraft = async (_source, _revision, _command, draftId) => {
      cloneId = draftId
      throw new ApiError(0, 'network_unknown', '网络结果未知')
    }
    const reads: string[] = []
    client.getWorkflowDraft = async draftId => {
      reads.push(draftId)
      return draftId === cloneId ? { ...readback, draft: { ...readback.draft, draft_id: draftId } } : frozen
    }
    render(<EditorShell client={client} />)
    fireEvent.click(screen.getByRole('button', { name: '打开工作流目录' }))
    const library = screen.getByRole('complementary', { name: '工作流目录' })
    await within(library).findByText('三步交付流程')
    fireEvent.click(within(library).getByRole('button', { name: /三步交付流程/ }))
    await screen.findByRole('button', { name: '创建新草稿继续编辑' })
    fireEvent.click(screen.getByRole('button', { name: '创建新草稿继续编辑' }))
    await screen.findByText('已核对新草稿的创建结果。')
    expect(cloneId).toMatch(/^wdraft_/)
    expect(reads).toContain(cloneId)
  })

  it('shows builtin templates on the home view, keeps readonly inspection clean, and isolates blank vs generated modes', async () => {
    const user = userEvent.setup()
    const { client } = mockClient()
    const createDraftSpy = vi.fn()
    const planSpy = vi.fn(async () => ({
      workflow_draft: WORKFLOW_EDITOR_FIXTURE.drafts.normal,
      metadata: null,
      explanation: { mode: 'direct' as const, reasons: [], starting_point: 'direct' as const, node_count: 3, writing_nodes: ['implement'], models: [], budget: THREE_STEP_SOURCE.default_budget, concurrency: 1 as const, auto_run_eligible: false, auto_run_reason: 'approval_only' as const },
      diagnostics: [],
    }))
    client.createWorkflowDraft = createDraftSpy
    client.planWorkflow = planSpy
    client.listWorkflowDefinitions = async () => [
      {
        workflow_definition_id: 'builtin_direct_workflow',
        origin: 'builtin',
        source_revision: 1,
        revoked: false,
        desired_ahead_of_published: false,
        source: {
          ...THREE_STEP_SOURCE,
          nodes: [THREE_STEP_SOURCE.nodes[0]!],
          edges: [],
          required_outputs: [{ node_id: 'research', output_slot: 'result' }],
          workflow_definition_id: 'builtin_direct_workflow',
          name: 'Direct',
          description: 'Run one task in the invoking Session.',
          origin: 'builtin',
        },
        head: { workflow_revision_id: 'wrev_direct', row_version: 1, enabled: true },
        published_revision: { created_at: '2026-12-01T00:00:00Z' },
      },
      {
        workflow_definition_id: 'builtin_explore_implement_verify',
        origin: 'builtin',
        source_revision: 1,
        revoked: false,
        desired_ahead_of_published: false,
        source: {
          ...THREE_STEP_SOURCE,
          workflow_definition_id: 'builtin_explore_implement_verify',
          name: 'Explore Implement Verify',
          description: 'Minimal editable multi-Agent suggestion.',
          origin: 'builtin',
        },
        head: { workflow_revision_id: 'wrev_builtin', row_version: 1, enabled: true },
        published_revision: { created_at: '2026-12-01T00:00:00Z' },
      },
    ]

    render(<EditorShell client={client} />)

    // 07.1: Both builtin templates appear directly on landing without opening sidebar directory; mode vs action separated.
    const catalog = screen.getByRole('region', { name: '可用模板与最近草稿' })
    expect(await within(catalog).findByRole('button', { name: /直接执行/ })).toBeTruthy()
    expect(within(catalog).getByRole('button', { name: /探索、实现与验证/ })).toBeTruthy()
    expect(screen.getByRole('tab', { name: '空白创建' })).toBeTruthy()
    expect(screen.getByRole('tab', { name: '按描述生成' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '创建空白草稿' })).toBeTruthy()
    expect(planSpy).not.toHaveBeenCalled()

    // 07.2: Separate names, switching tabs never sends, form state preserved, preview before saving/discarding.
    await user.type(screen.getByLabelText('空白模板名称'), '专属')
    await user.click(screen.getByRole('tab', { name: '按描述生成' }))
    expect(planSpy).not.toHaveBeenCalled()
    expect((screen.getByLabelText('生成模板名称') as HTMLInputElement).value).toBe('新建工作流')
    const taskInput = screen.getByLabelText('任务') as HTMLTextAreaElement
    const useModelBox = screen.getByLabelText(/使用当前模型分类/) as HTMLInputElement
    const scoutBox = screen.getByLabelText('只读检查项目目录') as HTMLInputElement
    expect(useModelBox.checked).toBe(true)
    expect(scoutBox.checked).toBe(false)
    await user.type(taskInput, '保留我的任务草稿')
    await user.click(scoutBox)

    await user.click(screen.getByRole('tab', { name: '空白创建' }))
    await user.click(screen.getByRole('tab', { name: '按描述生成' }))
    expect(planSpy).not.toHaveBeenCalled()
    expect((screen.getByLabelText('任务') as HTMLTextAreaElement).value).toBe('保留我的任务草稿')
    expect((screen.getByLabelText('只读检查项目目录') as HTMLInputElement).checked).toBe(true)
    const outbound = screen.getByLabelText('将发送的信息')
    expect(outbound.textContent).toContain('保留我的任务草稿')
    expect(outbound.textContent).toContain('附带项目目录只读摘要')
    expect(screen.getByRole('button', { name: '生成模板草稿' })).toBeTruthy()

    // 07.3: Selecting builtin template shows summary + steps/permissions without lifecycle clutter or creating draft; back does not create draft.
    await user.click(within(catalog).getByRole('button', { name: /探索、实现与验证/ }))
    expect(await screen.findByRole('heading', { name: '探索、实现与验证' })).toBeTruthy()
    expect(screen.getByText('内置原件 · 只读')).toBeTruthy()
    expect(screen.getByRole('button', { name: '创建可编辑副本' })).toBeTruthy()
    expect(screen.queryByRole('region', { name: '定义生命周期' })).toBeNull()
    expect(screen.getByRole('region', { name: '模板摘要' }).textContent).toContain('3 步')
    expect(screen.getByRole('region', { name: '模板步骤与权限' }).textContent).toContain('可写入工作区')
    expect(createDraftSpy).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: '返回模板列表' }))
    expect(createDraftSpy).not.toHaveBeenCalled()
    expect(await screen.findByRole('tab', { name: '空白创建' })).toBeTruthy()
  })

  it('previews generated drafts before saving or discarding and preserves inputs on failure', async () => {
    const user = userEvent.setup()
    const { client } = mockClient()
    const generated = fixtureDraft({ ...THREE_STEP_SOURCE, name: '生成的预览草稿' }, { draft_id: 'wdraft_gen_preview' })
    client.planWorkflow = vi.fn()
      .mockRejectedValueOnce(new ApiError(503, 'busy', '模型服务忙'))
      .mockResolvedValue({
        workflow_draft: generated,
        metadata: null,
        explanation: { mode: 'multi', reasons: [], starting_point: 'grammar', node_count: 3, writing_nodes: ['implement'], models: [], budget: THREE_STEP_SOURCE.default_budget, concurrency: 1, auto_run_eligible: false, auto_run_reason: 'approval_only' },
        diagnostics: [],
      })

    render(<EditorShell client={client} />)
    await user.click(screen.getByRole('tab', { name: '按描述生成' }))
    await user.type(screen.getByLabelText('任务'), '检查并生成测试计划')
    await user.click(screen.getByRole('button', { name: '生成模板草稿' }))

    // Failure keeps inputs intact.
    await screen.findByText('模型服务忙')
    expect((screen.getByLabelText('任务') as HTMLTextAreaElement).value).toBe('检查并生成测试计划')

    // Second attempt shows preview instead of entering editor or running.
    await user.click(screen.getByRole('button', { name: '生成模板草稿' }))
    const preview = await screen.findByRole('region', { name: '生成草稿预览' })
    expect(within(preview).getByText('生成的预览草稿')).toBeTruthy()
    expect(within(preview).getByText(/尚未运行任何任务/)).toBeTruthy()
    expect(screen.queryByRole('region', { name: '发布审核' })).toBeNull()

    // Discarding preview keeps form and does not enter editor.
    await user.click(screen.getByRole('button', { name: '放弃草稿' }))
    expect(screen.queryByRole('region', { name: '生成草稿预览' })).toBeNull()
    expect((screen.getByLabelText('任务') as HTMLTextAreaElement).value).toBe('检查并生成测试计划')

    // Generating and saving enters editor.
    await user.click(screen.getByRole('button', { name: '生成模板草稿' }))
    await screen.findByRole('region', { name: '生成草稿预览' })
    await user.click(screen.getByRole('button', { name: '保存并进入编辑' }))
    await screen.findByRole('region', { name: '发布审核' })
    expect((screen.getByLabelText('工作流名称') as HTMLInputElement).value).toBe('生成的预览草稿')
  })

  it('moves focus to the newly created editable copy and locates blocking issues step by step without replacing missing agent refs', async () => {
    const user = userEvent.setup()
    const { client } = mockClient()
    const builtin = {
      workflow_definition_id: 'builtin_explore_implement_verify',
      origin: 'builtin' as const,
      source_revision: 1,
      revoked: false,
      desired_ahead_of_published: false,
      source: {
        ...THREE_STEP_SOURCE,
        workflow_definition_id: 'builtin_explore_implement_verify',
        name: 'Explore Implement Verify',
        origin: 'builtin' as const,
      },
      head: { workflow_revision_id: 'wrev_builtin', row_version: 1, enabled: true },
      published_revision: { created_at: '2026-12-01T00:00:00Z' },
    }
    const missingRefSource = structuredClone(THREE_STEP_SOURCE)
    missingRefSource.nodes[1]!.agent_definition_ref = {
      definition_id: 'missing_custom_agent',
      version_id: 'adev_missing_1',
      content_hash: 'c'.repeat(64),
    }
    missingRefSource.nodes[1]!.access_mode = 'write'
    const draftWith3Issues = fixtureDraft(missingRefSource, {
      draft_id: 'wdraft_copy_issues',
      status: 'invalid',
      diagnostics: [
        { severity: 'error', code: 'agent_version_unresolved', node_id: 'implement', edge_id: null, message: 'missing agent' },
        { severity: 'error', code: 'access_mode_escalation', node_id: 'implement', edge_id: null, message: 'write exceeds ceiling' },
        { severity: 'error', code: 'invoking_session_shape_invalid', node_id: 'research', edge_id: null, message: 'invalid scope' },
      ],
    })
    const draftWith2Issues = fixtureDraft(missingRefSource, {
      draft_id: 'wdraft_copy_issues',
      status: 'invalid',
      row_version: 2,
      diagnostics: [
        { severity: 'error', code: 'access_mode_escalation', node_id: 'implement', edge_id: null, message: 'write exceeds ceiling' },
        { severity: 'error', code: 'invoking_session_shape_invalid', node_id: 'research', edge_id: null, message: 'invalid scope' },
      ],
    })
    client.listWorkflowDefinitions = async () => [builtin]
    client.createWorkflowDraft = async () => draftWith3Issues
    client.updateWorkflowDraft = async () => draftWith2Issues

    render(<EditorShell client={client} />)
    const catalog = screen.getByRole('region', { name: '可用模板与最近草稿' })
    await user.click(await within(catalog).findByRole('button', { name: /探索、实现与验证/ }))
    await user.click(screen.getByRole('button', { name: '创建可编辑副本' }))

    // Focus lands on new copy editor, publish is blocked, and issue count action is clickable.
    await screen.findByRole('region', { name: '发布审核' })
    expect(document.activeElement).toBe(screen.getByLabelText('工作流名称'))
    expect((screen.getByRole('button', { name: '发布模板版本' }) as HTMLButtonElement).disabled).toBe(true)

    await user.click(screen.getByRole('button', { name: '3 项问题 · 查看并定位' }))
    const agentSelect = screen.getByLabelText('助手定义') as HTMLSelectElement
    expect(document.activeElement).toBe(agentSelect)
    // Original missing reference is preserved, never silently replaced.
    expect(agentSelect.value).toBe('missing_custom_agent')

    // Fixing the first issue updates the count to 2 and keeps blocking publish.
    await user.selectOptions(agentSelect, 'writer')
    const checkBtn = screen.getByRole('button', { name: '检查草稿' })
    await user.click(checkBtn)
    await screen.findByRole('button', { name: '2 项问题 · 查看并定位' })
    expect((screen.getByRole('button', { name: '发布模板版本' }) as HTMLButtonElement).disabled).toBe(true)

    // Clicking the updated counter jumps directly to the next blocking node and field.
    await user.click(screen.getByRole('button', { name: '2 项问题 · 查看并定位' }))
    expect(document.activeElement).toBe(screen.getByLabelText('文件操作权限'))
  })

  it('orders id-sorted explore-implement-verify steps by dependency, maps permissions by node_id, aggregates unpublished agents, and gives cards button affordances', async () => {
    const user = userEvent.setup()
    const { client } = mockClient()
    const [research, implement, review] = THREE_STEP_SOURCE.nodes
    const idSortedSource: WorkflowDefinitionSourceWire = {
      ...THREE_STEP_SOURCE,
      workflow_definition_id: 'builtin_explore_implement_verify',
      name: 'Explore Implement Verify',
      origin: 'builtin',
      nodes: [
        {
          ...implement!,
          node_id: 'implement',
          access_mode: 'write',
          task_contract: { ...implement!.task_contract, objective: 'Implement the requested change' },
        },
        {
          ...research!,
          node_id: 'explore',
          access_mode: 'read',
          task_contract: { ...research!.task_contract, objective: 'Explore the repository and plan' },
        },
        {
          ...review!,
          node_id: 'verify',
          access_mode: 'read',
          task_contract: { ...review!.task_contract, objective: 'Verify behavior and report results' },
        },
      ],
      edges: [
        { from_node_id: 'explore', to_node_id: 'implement' },
        { from_node_id: 'implement', to_node_id: 'verify' },
      ],
      required_outputs: [{ node_id: 'verify', output_slot: 'result' }],
    }
    client.listAgentDefinitions = async () => [
      fixtureAgent('researcher', '探索助手', { published: false }),
      fixtureAgent('writer', '实现助手', { accessMode: 'write', published: false }),
      fixtureAgent('reviewer', '验证助手', { published: false }),
    ]
    client.listWorkflowDefinitions = async () => [
      {
        workflow_definition_id: 'builtin_explore_implement_verify',
        origin: 'builtin',
        source_revision: 1,
        revoked: false,
        desired_ahead_of_published: false,
        source: idSortedSource,
        head: { workflow_revision_id: 'wrev_builtin', row_version: 1, enabled: true },
        published_revision: { created_at: '2026-12-01T00:00:00Z' },
      },
    ]

    render(<EditorShell client={client} />)

    const catalog = screen.getByRole('region', { name: '可用模板与最近草稿' })
    const card = await within(catalog).findByRole('button', { name: /探索、实现与验证/ })
    expect(card.className).toContain('editor-button')
    expect(card.className).not.toContain('workflow-library-item')
    expect(card.textContent).toContain('查看 →')
    expect(card.querySelector('p')).toBeNull()
    expect(card.textContent?.match(/助手未发布可用版本：/g)).toHaveLength(1)
    expect(card.textContent).toContain('助手未发布可用版本：探索助手、实现助手、验证助手')

    await user.click(card)

    const summary = await screen.findByRole('region', { name: '模板摘要' })
    expect(summary.textContent?.match(/助手未发布可用版本：/g)).toHaveLength(1)
    expect(summary.textContent).toContain('助手未发布可用版本：探索助手、实现助手、验证助手')

    const stepsRegion = screen.getByRole('region', { name: '模板步骤与权限' })
    expect(stepsRegion.querySelector('ol')).toBeNull()
    const items = within(stepsRegion).getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[0]!.textContent).toContain('Explore the repository and plan')
    expect(items[0]!.textContent).toContain('第 1 阶段')
    expect(items[0]!.textContent).toContain('助手：探索助手（未发布）')
    expect(items[0]!.textContent).toContain('权限：只读')
    expect(items[0]!.textContent).not.toContain('前置：')
    expect(items[0]!.textContent).not.toMatch(/^1\./)
    expect(items[1]!.textContent).toContain('Implement the requested change')
    expect(items[1]!.textContent).toContain('第 2 阶段')
    expect(items[1]!.textContent).toContain('助手：实现助手（未发布）')
    expect(items[1]!.textContent).toContain('权限：可写入工作区')
    expect(items[1]!.textContent).not.toContain('前置：')
    expect(items[1]!.textContent).not.toMatch(/^2\./)
    expect(items[2]!.textContent).toContain('Verify behavior and report results')
    expect(items[2]!.textContent).toContain('第 3 阶段')
    expect(items[2]!.textContent).toContain('助手：验证助手（未发布）')
    expect(items[2]!.textContent).toContain('权限：只读')
    expect(items[2]!.textContent).not.toContain('前置：')
    expect(items[2]!.textContent).not.toMatch(/^3\./)

    // Source order stays untouched.
    expect(idSortedSource.nodes.map(node => node.node_id)).toEqual(['implement', 'explore', 'verify'])
  })

  it('keeps explicit prerequisite labels for branching, parallel, join, missing, and cyclic template steps', async () => {
    const user = userEvent.setup()
    const { client } = mockClient()
    const [research, implement, review] = THREE_STEP_SOURCE.nodes
    const diamondSource: WorkflowDefinitionSourceWire = {
      ...THREE_STEP_SOURCE,
      workflow_definition_id: 'parallel_diamond',
      name: '分支汇聚流程',
      nodes: [
        { ...research!, node_id: 'start', task_contract: { ...research!.task_contract, objective: '起点步骤' } },
        { ...research!, node_id: 'left', task_contract: { ...research!.task_contract, objective: '左分支' } },
        { ...implement!, node_id: 'right', access_mode: 'write', task_contract: { ...implement!.task_contract, objective: '右分支' } },
        { ...research!, node_id: 'after_right', task_contract: { ...research!.task_contract, objective: '右分支续接' } },
        { ...review!, node_id: 'merge', task_contract: { ...review!.task_contract, objective: '汇聚验证' } },
      ],
      edges: [
        { from_node_id: 'start', to_node_id: 'left' },
        { from_node_id: 'start', to_node_id: 'right' },
        { from_node_id: 'right', to_node_id: 'after_right' },
        { from_node_id: 'left', to_node_id: 'merge' },
        { from_node_id: 'after_right', to_node_id: 'merge' },
      ],
      required_outputs: [{ node_id: 'merge', output_slot: 'result' }],
    }
    const brokenSource: WorkflowDefinitionSourceWire = {
      ...THREE_STEP_SOURCE,
      workflow_definition_id: 'broken_cycle_missing',
      name: '环与缺失前置流程',
      nodes: [
        { ...research!, node_id: 'a', task_contract: { ...research!.task_contract, objective: '循环甲' } },
        { ...implement!, node_id: 'b', task_contract: { ...implement!.task_contract, objective: '循环乙' } },
        { ...review!, node_id: 'c', task_contract: { ...review!.task_contract, objective: '缺失上游节点' } },
      ],
      edges: [
        { from_node_id: 'a', to_node_id: 'b' },
        { from_node_id: 'b', to_node_id: 'a' },
        { from_node_id: 'ghost_step', to_node_id: 'c' },
      ],
      required_outputs: [{ node_id: 'c', output_slot: 'result' }],
    }
    client.listWorkflowDefinitions = async () => [
      {
        workflow_definition_id: 'parallel_diamond',
        origin: 'user',
        source_revision: 1,
        revoked: false,
        desired_ahead_of_published: false,
        source: diamondSource,
        head: { workflow_revision_id: 'wrev_diamond', row_version: 1, enabled: true },
        published_revision: { created_at: '2026-12-01T00:00:00Z' },
      },
      {
        workflow_definition_id: 'broken_cycle_missing',
        origin: 'user',
        source_revision: 1,
        revoked: false,
        desired_ahead_of_published: false,
        source: brokenSource,
        head: { workflow_revision_id: 'wrev_broken', row_version: 1, enabled: true },
        published_revision: { created_at: '2026-12-01T00:00:00Z' },
      },
    ]

    render(<EditorShell client={client} />)
    const catalog = screen.getByRole('region', { name: '可用模板与最近草稿' })

    await user.click(await within(catalog).findByRole('button', { name: /分支汇聚流程/ }))
    const diamondItems = within(await screen.findByRole('region', { name: '模板步骤与权限' })).getAllByRole('listitem')
    expect(diamondItems).toHaveLength(5)
    expect(diamondItems[0]!.textContent).not.toContain('前置：')
    expect(diamondItems[1]!.textContent).toContain('同级可并行')
    expect(diamondItems[1]!.textContent).toContain('前置：起点步骤')
    expect(diamondItems[2]!.textContent).toContain('同级可并行')
    expect(diamondItems[2]!.textContent).toContain('前置：起点步骤')
    expect(diamondItems[3]!.textContent).toContain('第 3 阶段')
    expect(diamondItems[3]!.textContent).toContain('前置：右分支')
    expect(diamondItems[4]!.textContent).toContain('第 4 阶段')
    expect(diamondItems[4]!.textContent).toContain('前置：左分支、右分支续接')

    await user.click(screen.getByRole('button', { name: '返回模板列表' }))
    await user.click(await within(screen.getByRole('region', { name: '可用模板与最近草稿' })).findByRole('button', { name: /环与缺失前置流程/ }))
    const brokenItems = within(await screen.findByRole('region', { name: '模板步骤与权限' })).getAllByRole('listitem')
    expect(brokenItems).toHaveLength(3)
    const brokenByTitle = (title: string) => {
      const match = brokenItems.find(item => item.firstElementChild?.textContent === title)
      if (!match) throw new Error(`missing step ${title}`)
      return match.textContent ?? ''
    }
    expect(brokenByTitle('循环甲')).toContain('前置：循环乙')
    expect(brokenByTitle('循环乙')).toContain('前置：循环甲')
    expect(brokenByTitle('缺失上游节点')).toContain('前置：ghost_step（缺失）')
  })
})
