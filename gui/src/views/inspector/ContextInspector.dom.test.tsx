// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../../api/client'
import type { ResolvedContext } from '../../api/management'
import { inspectorResources } from '../../state/inspectorResources'
import { ContextInspector } from './ContextInspector'

function response(value: unknown) {
  return new Response(JSON.stringify(value), { status: 200, headers: { 'content-type': 'application/json' } })
}

function value(session = 'session_a', run = 'run_one', request = 'request_new'): ResolvedContext {
  return {
    workspace_id: 'ws_1', session_id: session, task_run_id: `task_${session}`, agent_run_id: run,
    available_runs: [{ agent_run_id: 'run_one', label: '对话运行' }, { agent_run_id: 'run_two', label: '工作流叶子' }],
    status: 'resolved', preferences: [], profile: null, source_revisions: [], preference_digest: null,
    omitted_count: 0, refresh_status: 'ok', knowledge: [], memory_selection_id: null,
    pending_learning_count: 0, convention_count: 0, language: null, verbosity: null,
    available_requests: [
      { model_request_id: 'request_old', attempt_ordinal: 1, purpose: 'agent', state: 'completed', admitted_at: '' },
      { model_request_id: 'request_new', attempt_ordinal: 2, purpose: 'agent', state: 'completed', admitted_at: '' },
    ],
    request_inspection: {
      status: 'recorded', model_request_id: request, context_revision: 2, attempt_ordinal: 2,
      unknown_access_count: 1, omitted_count: 3, estimated_context_tokens: 100, estimator: 'pi_estimator',
      groups: [
        { key: 'rules', label: '规则与提示约束', sources: [{
          kind: 'project_instruction', source_id: 'gui/AGENTS.md', label: `${session}/${run}/${request}`,
          path: 'gui/AGENTS.md', scope: 'gui', state: 'included', reason_label: '目标路径的祖先规则',
          current_status: 'stale', body_status: 'historical_body_unavailable', content_sha256: 'a'.repeat(64),
        }] },
        { key: 'files', label: '文件与检索', sources: [] },
        { key: 'knowledge', label: '知识、Skills 与偏好', sources: [] },
        { key: 'summary', label: '摘要与检查点', sources: [] },
      ],
    },
  }
}

describe('request-scoped ContextInspector', () => {
  beforeEach(() => inspectorResources.clear())
  afterEach(cleanup)

  it('identifies returned code signatures without claiming a complete file read', async () => {
    const context = value()
    context.request_inspection!.groups[1]!.sources = [{
      kind: 'code_symbol', source_id: 'symbol_one', label: 'src/service.py',
      path: 'src/service.py', state: 'included', extent: 'signature', start_line: 3, end_line: 4,
      reason_label: '实际返回的结构候选片段；编辑前需读取源码',
      current_status: 'matches', body_status: 'historical_body_unavailable',
    }]
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(context) })
    render(<ContextInspector active client={client} workspaceId="ws_1" sessionId="session_a" currentTaskRunId="task_a" />)
    await screen.findByText('第 3–4 行（签名片段）')
    expect(screen.getByText('已纳入请求 · 实际返回的结构候选片段；编辑前需读取源码')).toBeDefined()
  })

  it('keeps historical success separate from stale files, unversioned results and model prose', async () => {
    const context = value()
    context.request_inspection!.evidence_bundles = [{ entry_id: 'cmp_1', status: 'recorded', value: {
      evidence_digest: 'a'.repeat(64), goals: [{ record_id: 'rec_1', position: 1 }],
      facts: [
        { execution_id: 'tex_1', kind: 'test_result', validator_kind: 'pytest', status: 'passed', exit_code: 0, current_status: 'stale', coverage: 'observed_files_only', files: [{ path: 'src/service.py', sha256: 'b'.repeat(64) }], artifact_ids: [] },
        { execution_id: 'tex_2', kind: 'command_result', validator_kind: null, status: 'exited', exit_code: 0, current_status: 'unversioned', coverage: 'unversioned', files: [], artifact_ids: [] },
      ], pending: [], unknown_execution_ids: ['tex_2'], omitted_file_count: 0, omitted_unknown_count: 0,
    } }]
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(context) })
    render(<ContextInspector active client={client} workspaceId="ws_1" sessionId="session_a" currentTaskRunId="task_a" />)
    await screen.findByText('测试命令历史结果 · 通过 · exit 0')
    expect(screen.getByText('文件版本已变化，需要重新验证')).toBeDefined()
    expect(screen.getByText('普通命令历史结果 · 已退出 · exit 0')).toBeDefined()
    expect(screen.getByText('缺少文件版本，不能作为当前版本测试通过的依据')).toBeDefined()
    expect(screen.getByText(/模型摘要与建议未经验证/)).toBeDefined()
  })

  it('shows missing saved evidence without reconstructing it from the summary', async () => {
    const context = value()
    context.request_inspection!.evidence_bundles = [{ entry_id: 'cmp_missing', status: 'unavailable', message: '原始压缩证据不可用，不能补造。' }]
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(context) })
    render(<ContextInspector active client={client} workspaceId="ws_1" sessionId="session_a" currentTaskRunId="task_a" />)
    await screen.findByText('原始压缩证据不可用，不能补造。')
    expect(screen.queryByText(/测试命令历史结果/)).toBeNull()
  })

  it('shows source groups, coverage limits and current changes separately from recorded inclusion', async () => {
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(value()) })
    render(<ContextInspector active client={client} workspaceId="ws_1" sessionId="session_a" currentTaskRunId="task_a" />)
    await screen.findByText('session_a/run_one/request_new')
    expect(screen.getByText('已纳入请求 · 目标路径的祖先规则')).toBeDefined()
    expect(screen.getByText('当前文件已变化，历史正文不可用')).toBeDefined()
    expect(screen.getByText('文件与检索')).toBeDefined()
    expect(screen.getByText('知识、Skills 与偏好')).toBeDefined()
    expect(screen.getByText('摘要与检查点')).toBeDefined()
    expect(screen.getByText(/路径覆盖未知/)).toBeDefined()
    expect(screen.getByText('未纳入或省略明细：3 项。')).toBeDefined()
  })

  it('selects a specific request and clears that request when the run changes', async () => {
    const calls: URL[] = []
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async url => {
      const query = new URL(String(url), 'http://localhost')
      calls.push(query)
      return response(value('session_a', query.searchParams.get('agent_run_id') ?? 'run_one', query.searchParams.get('model_request_id') ?? 'request_new'))
    } })
    const user = userEvent.setup()
    render(<ContextInspector active client={client} workspaceId="ws_1" sessionId="session_a" currentTaskRunId="task_a" />)
    await screen.findByText('session_a/run_one/request_new')
    await user.selectOptions(screen.getByLabelText('选择上下文请求'), 'request_old')
    await screen.findByText('session_a/run_one/request_old')
    expect(screen.queryByText('session_a/run_one/request_new')).toBeNull()
    await user.selectOptions(screen.getByLabelText('选择上下文运行'), 'run_two')
    await screen.findByText('session_a/run_two/request_new')
    expect(calls.at(-1)!.searchParams.get('model_request_id')).toBeNull()
    expect(calls.at(-1)!.searchParams.get('agent_run_id')).toBe('run_two')
  })

  it('hides old sources immediately on task/session change and ignores late request responses', async () => {
    const calls: URL[] = []
    let release: ((value: Response) => void) | undefined
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async url => {
      const query = new URL(String(url), 'http://localhost')
      calls.push(query)
      if (query.searchParams.get('model_request_id') === 'request_old') return new Promise<Response>(resolve => { release = resolve })
      return response(value(query.searchParams.get('session_id')!, query.searchParams.get('agent_run_id') ?? 'run_one'))
    } })
    const user = userEvent.setup()
    const props = { active: true, client, workspaceId: 'ws_1' }
    const view = render(<ContextInspector {...props} sessionId="session_a" currentTaskRunId="task_a" />)
    await screen.findByText('session_a/run_one/request_new')
    await user.selectOptions(screen.getByLabelText('选择上下文请求'), 'request_old')
    expect(screen.queryByText('session_a/run_one/request_new')).toBeNull()
    view.rerender(<ContextInspector {...props} sessionId="session_b" currentTaskRunId="task_b" />)
    await screen.findByText('session_b/run_one/request_new')
    expect(calls.at(-1)!.searchParams.get('model_request_id')).toBeNull()
    await act(async () => { release!(response(value('session_a', 'run_one', 'request_old'))) })
    expect(screen.queryByText('session_a/run_one/request_old')).toBeNull()
    expect(screen.getByText('session_b/run_one/request_new')).toBeDefined()
  })

  it('marks historical requests without metadata and escapes source labels', async () => {
    const legacy = value()
    legacy.request_inspection = { status: 'not_recorded', model_request_id: 'old', message: '历史请求来源未记录。', groups: [] }
    const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(legacy) })
    const view = render(<ContextInspector active client={client} workspaceId="ws_1" sessionId="session_a" />)
    await screen.findByText('历史请求来源未记录。')
    expect(screen.queryByText('session_a/run_one/request_new')).toBeNull()
    view.unmount()
    inspectorResources.clear()
    const unsafe = value()
    unsafe.request_inspection!.groups[0].sources[0].label = '<img src=x onerror=alert(1)>'
    const other = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(unsafe) })
    const rendered = render(<ContextInspector active client={other} workspaceId="ws_1" sessionId="session_b" />)
    await screen.findByText('<img src=x onerror=alert(1)>')
    expect(rendered.container.querySelector('img')).toBeNull()
  })
})

it('pages authoritative compacted history and locates truncated user text', async () => {
  inspectorResources.clear()
  const calls: URL[] = []
  const client = new ApiClient({baseUrl: '', token: '', fetchImpl: async raw => {
    const url = new URL(String(raw), 'http://localhost')
    calls.push(url)
    const page = Number(url.searchParams.get('page') ?? 0)
    const state = value()
    state.request_inspection!.evidence_bundles = [{
      entry_id: 'compact', status: 'recorded',
      history_page: {
        page, total: 12, has_more: page === 0,
        items: [{
          kind: 'goals', reference: {position: page ? 90 : 2},
          content: page ? '第二页原始消息' : '第一页原始消息', content_truncated: page === 0,
        }],
      },
    }]
    return response(state)
  }})
  render(<ContextInspector active client={client} workspaceId="ws_1" sessionId="history" />)
  await screen.findByText('完整历史共 12 项 · 第 1 页')
  expect(screen.getByText(/原文开头/)).toBeTruthy()
  expect(screen.getByText('用户消息 · 对话记录 #2')).toBeTruthy()
  await userEvent.click(screen.getByRole('button', {name: '历史下一页'}))
  await screen.findByText('第二页原始消息')
  expect(calls.at(-1)!.searchParams.get('page')).toBe('1')
  await userEvent.click(screen.getByRole('button', {name: '历史上一页'}))
  await screen.findByText('第一页原始消息')
})

it('leads with what was referenced, opens available sources, hides tech stats in details, and avoids equating uncollected with unused', async () => {
  inspectorResources.clear()
  const opened: unknown[] = []
  const context = value()
  context.request_inspection!.groups[1]!.sources = [
    {
      kind: 'file', source_id: 'file_open', label: 'src/app.py', path: 'src/app.py',
      state: 'included', start_line: 10, end_line: 20, extent: 'line_prefix',
      reason_label: '已读取前 20 行', current_status: 'matches', body_status: 'available',
    },
    {
      kind: 'file', source_id: 'file_unavail', label: 'src/missing.py', path: 'src/missing.py',
      state: 'unavailable', reason_label: '工作区不可访问',
      current_status: 'unavailable', body_status: 'historical_body_unavailable',
    },
  ]
  const client = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(context) })
  const rendered = render(
    <ContextInspector
      active
      client={client}
      workspaceId="ws_1"
      sessionId="session_a"
      currentTaskRunId="task_a"
      onOpenFile={target => opened.push(target)}
    />,
  )
  await screen.findByRole('region', { name: '这次参考了什么' })
  const techDetails = Array.from(rendered.container.querySelectorAll('details')).find(el =>
    el.textContent?.includes('请求编号、运行范围与统计'),
  )!
  expect(techDetails).toBeTruthy()
  expect(techDetails.open).toBe(false)
  await userEvent.click(screen.getAllByRole('button', { name: '打开来源' })[0])
  expect(opened[0]).toEqual({ kind: 'workspace', path: 'src/app.py', line: 10 })
  await userEvent.click(screen.getAllByRole('button', { name: '打开来源' })[1])
  expect(opened[1]).toEqual({ kind: 'workspace', path: 'gui/AGENTS.md' })
  expect(screen.getByText('未纳入或受限：当前文件不可读取')).toBeDefined()
  expect(screen.getByText(/截断提示：仅纳入局部片段/)).toBeDefined()

  rendered.unmount()
  inspectorResources.clear()
  const uncollected = value('session_b')
  uncollected.request_inspection = { status: 'not_recorded', model_request_id: 'req_1', message: '未记录请求来源。', groups: [] }
  const client2 = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => response(uncollected) })
  render(<ContextInspector active client={client2} workspaceId="ws_1" sessionId="session_b" />)
  await screen.findByText(/未采集本轮请求的文件检索明细/)
})
