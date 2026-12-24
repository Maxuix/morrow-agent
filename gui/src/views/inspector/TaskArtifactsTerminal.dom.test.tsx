// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../../api/client'
import type { TaskArtifactsWire } from '../../api/types'
import { ActivityStore } from '../../state/activity'
import { InspectorStore, type InspectorScope } from '../../state/inspector'
import { inspectorResources } from '../../state/inspectorResources'
import { ChatInspector } from './ChatInspector'
import { TaskArtifactsInspector } from './TaskArtifactsInspector'
import { TerminalOutputInspector } from './TerminalOutputInspector'

const artifactScope: InspectorScope = { workspaceId: 'ws_artifacts', sessionId: 'se_artifacts' }
const terminalScope: InspectorScope = { workspaceId: 'ws_terminal', sessionId: 'se_terminal' }

const task = {
  task_run_id: 'task_artifacts',
  session_id: artifactScope.sessionId,
  purpose: 'user' as const,
  status: 'ready_for_acceptance' as const,
  attempt: 1,
  row_version: 4,
  created_at: '2026-01-01T10:00:00+00:00',
  updated_at: '2026-01-01T10:05:00+00:00',
  accepted_at: null,
  closed_at: null,
}

const baseArtifact = {
  contract: null,
  session_id: artifactScope.sessionId,
  task_run_id: task.task_run_id,
  workflow_run_id: null,
  node_run_id: null,
  output_slot: null,
  provenance: [{ kind: 'task', role: 'result', reference_id: 'outcome_ref' }],
  created_at: '2026-01-01T10:05:00+00:00',
  updated_at: '2026-01-01T10:05:00+00:00',
}

const artifactsFixture: TaskArtifactsWire = {
  schema_version: 1,
  session_id: artifactScope.sessionId,
  task_run_id: task.task_run_id,
  title: '实现任务',
  status: 'ready_for_acceptance',
  purpose: 'user',
  workflow_run_id: null,
  workflow_run_ids: [],
  node_run_id: null,
  task,
  outcomes: [{
    outcome_id: 'outcome_artifacts',
    task_run_id: task.task_run_id,
    session_id: artifactScope.sessionId,
    version: 1,
    task_status: 'ready_for_acceptance',
    summary: '实现已完成，等待审阅。',
    trigger: 'task_completed',
    completion_basis: 'tests',
    changed_paths: ['src/app.py'],
    side_effects: [],
    unresolved_items: [],
    feedback: [],
    artifact_refs: [],
    evidence_refs: [],
    created_at: '2026-01-01T10:05:00+00:00',
  }],
  artifacts: [
    {
      ...baseArtifact,
      artifact_id: 'art_patch',
      kind: 'implementation_patch',
      name: 'src/app.py 变更',
      path: 'src/app.py',
      mime: 'text/x-diff',
      source: 'task_evidence',
      availability: 'available',
      byte_size: 48,
      excerpt: '文件变更 Diff',
      diff: '+++ b/src/app.py\n+<script>alert(1)</script>',
      diff_truncated: false,
      content_complete: true,
      content_encoding: 'utf8',
      omission_reason: null,
      retention: 'standard',
      row_version: 1,
    },
    {
      ...baseArtifact,
      artifact_id: 'art_report',
      kind: 'report',
      name: '审阅报告',
      path: null,
      mime: 'text/plain',
      source: 'registered_result',
      availability: 'available',
      byte_size: 22,
      excerpt: '报告正文可按需读取。',
      diff: null,
      diff_truncated: false,
      content_complete: true,
      content_encoding: 'utf8',
      omission_reason: null,
      retention: 'standard',
      row_version: 2,
    },
  ],
  files: [{
    path: 'src/app.py',
    operation: 'modify',
    status: 'recorded',
    artifact_id: 'art_patch',
    source: 'task_evidence',
    availability: 'available',
    mime: 'text/x-diff',
    diff: '+++ b/src/app.py\n+<script>alert(1)</script>',
    diff_truncated: false,
    content_complete: true,
    content_encoding: 'utf8',
    omission_reason: null,
    message: null,
    updated_at: '2026-01-01T10:05:00+00:00',
  }],
  command_outputs: [],
  availability: 'available',
  message: null,
}

const terminalFixture: TaskArtifactsWire = {
  ...artifactsFixture,
  session_id: terminalScope.sessionId,
  task_run_id: 'task_terminal',
  title: '命令任务',
  task: { ...task, task_run_id: 'task_terminal', session_id: terminalScope.sessionId },
  outcomes: [],
  artifacts: [
    {
      ...baseArtifact,
      artifact_id: 'art_cmd',
      kind: 'command_output',
      name: 'bash 输出',
      path: null,
      mime: 'text/plain',
      source: 'command_output',
      availability: 'available',
      byte_size: 24,
      excerpt: '持久输出可按需读取。',
      diff: null,
      diff_truncated: false,
      content_complete: true,
      content_encoding: 'utf8',
      omission_reason: null,
      retention: 'standard',
      row_version: 1,
      session_id: terminalScope.sessionId,
      task_run_id: 'task_terminal',
    },
  ],
  files: [],
  command_outputs: [
    {
      tool_execution_id: 'tex_1',
      tool_name: 'bash',
      command_class: 'test',
      cwd: 'src',
      ordinal: 1,
      state: 'succeeded',
      disposition: 'recorded',
      started_at: '2026-01-01T10:00:00+00:00',
      ended_at: '2026-01-01T10:00:01+00:00',
      duration_ms: 1000,
      exit_code: 0,
      signal: null,
      output_artifact_id: 'art_cmd',
      output_availability: 'available',
      output_excerpt: '',
      output_truncated: false,
      output_source: 'artifact',
      message: null,
    },
    {
      tool_execution_id: 'tex_2',
      tool_name: 'run_command',
      command_class: 'lint',
      cwd: 'gui',
      ordinal: 2,
      state: 'failed',
      disposition: 'metadata_only',
      started_at: '2026-01-01T10:01:00+00:00',
      ended_at: '2026-01-01T10:01:01+00:00',
      duration_ms: 1000,
      exit_code: 1,
      signal: null,
      output_artifact_id: null,
      output_availability: 'not_persisted',
      output_excerpt: '<img src=x onerror=alert(1)>',
      output_truncated: true,
      output_source: 'none',
      message: '旧历史仅保留命令元数据。',
    },
  ],
  availability: 'partial',
  message: '部分历史输出仅保留安全元数据。',
}

function jsonResponse(value: unknown) {
  return new Response(JSON.stringify(value), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  })
}

function InspectorHarness({ store, client, scope, activityStore }: { store: InspectorStore; client: ApiClient; scope: InspectorScope; activityStore?: ActivityStore }) {
  return <ChatInspector
    store={store}
    bodyProps={{
      client,
      workspaceId: scope.workspaceId,
      sessionId: scope.sessionId,
      currentTaskRunId: scope === artifactScope ? task.task_run_id : 'task_terminal',
      activityStore,
    }}
  />
}

describe('Task artifacts and terminal inspectors', () => {
  let container: HTMLDivElement
  let root: Root
  let calls: { url: string; method: string; body: string | undefined }[]

  beforeEach(() => {
    sessionStorage.clear()
    inspectorResources.clear()
    calls = []
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    inspectorResources.clear()
  })

  it('keeps live commands scoped to the selected ordinary task', async () => {
    const api = new ApiClient({baseUrl:'', token:'', fetchImpl: async () => jsonResponse(terminalFixture)})
    const snapshot = {status:'live', content:{}, items:['tex_1','tex_other'].map(id => ({
      kind:'tool', activity_id:id, payload:{kind:'tool', tool_name:'bash'}, state:'running',
      started_at:new Date().toISOString(), safe_summary:id, identity:{tool_execution_id:id},
    }))}
    const activity = {subscribe:()=>()=>{}, getState:()=>snapshot} as unknown as ActivityStore
    act(() => root.render(<TerminalOutputInspector {...terminalScope} active client={api}
      target={{taskRunId:'task_terminal'}} activityStore={activity}/>))
    expect(await screen.findByText('tex_1')).toBeTruthy()
    expect(screen.queryByText('tex_other')).toBeNull()
  })

  it('uses different retention commands for two artifacts at the same version', async () => {
    const ids:string[] = []
    const api = new ApiClient({baseUrl:'',token:'',fetchImpl:async (url,init)=>{
      if (String(url).endsWith('/retention')) {
        ids.push(JSON.parse(String(init?.body)).command_id)
        return jsonResponse({disposition:'accepted'})
      }
      return jsonResponse({...artifactsFixture,artifacts:artifactsFixture.artifacts.map(item=>({...item,row_version:2}))})
    }})
    act(()=>root.render(<TaskArtifactsInspector {...artifactScope} target={{taskRunId:task.task_run_id}} active client={api}/>))
    const user = userEvent.setup()
    for (const name of [/src\/app.py 变更/, /审阅报告/]) {
      await user.click(await screen.findByRole('button',{name}))
      await user.click(await screen.findByRole('button',{name:'固定保留'}))
    }
    expect(new Set(ids).size).toBe(2)
  })

  it('shows one empty state without empty file sections or a preview column', async () => {
    const api = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => jsonResponse({
      ...artifactsFixture, status: null, task: null, outcomes: [], files: [], artifacts: [],
      availability: 'empty', message: '此会话还没有可显示的任务产物。',
    }) })
    const store = new InspectorStore()
    store.setScope(artifactScope)
    act(() => { store.openInspectorTab('artifacts'); root.render(<InspectorHarness store={store} client={api} scope={artifactScope} />) })
    expect(await screen.findByText('暂无产物')).toBeTruthy()
    expect(screen.queryByRole('region', { name: '文件变化' })).toBeNull()
    expect(screen.queryByRole('region', { name: '正文预览' })).toBeNull()
    expect(container.textContent).not.toContain('未开始')
    expect(container.textContent).not.toContain('选择左侧')
  })

  it('uses the server default and shares an explicitly selected task across evidence tabs', async () => {
    const api = new ApiClient({baseUrl:'', token:'', fetchImpl: async input => {
      calls.push({url:String(input), method:'GET', body:undefined})
      return jsonResponse(artifactsFixture)
    }})
    const store = new InspectorStore()
    store.setScope(artifactScope)
    const endpoint = `/v1/workspaces/${artifactScope.workspaceId}/sessions/${artifactScope.sessionId}/task-artifacts`
    act(() => {
      store.openInspectorTab('artifacts')
      root.render(<InspectorHarness store={store} client={api} scope={artifactScope} />)
    })
    await waitFor(() => expect(calls.some(call => call.url === endpoint)).toBe(true))
    act(() => store.openInspectorTab('terminal', {taskRunId:'task_explicit'}))
    await waitFor(() => expect(calls.some(call => call.url === endpoint + '?task_run_id=task_explicit')).toBe(true))
    act(() => store.openInspectorTab('changes'))
    expect(store.getState().targets).toMatchObject({
      artifacts:{taskRunId:'task_explicit'}, terminal:{taskRunId:'task_explicit'}, changes:{taskRunId:'task_explicit'},
    })
    act(() => store.openInspectorTab('artifacts'))
    expect(store.getState().targets.artifacts?.taskRunId).toBe('task_explicit')
  })

  it('keeps a real missing-content warning instead of replacing it with an empty state', async () => {
    const api = new ApiClient({ baseUrl: '', token: '', fetchImpl: async () => jsonResponse({
      ...artifactsFixture, task: null, outcomes: [], files: [], artifacts: [],
      availability: 'partial', message: '部分产物已丢失，请检查存储。',
    }) })
    const store = new InspectorStore()
    store.setScope(artifactScope)
    act(() => { store.openInspectorTab('artifacts'); root.render(<InspectorHarness store={store} client={api} scope={artifactScope} />) })
    expect(await screen.findByText('部分产物已丢失，请检查存储。')).toBeTruthy()
    expect(screen.queryByText('暂无产物')).toBeNull()
  })

  it('renders task changes safely and sends scoped outcome/retention commands', async () => {
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      workspaceId: artifactScope.workspaceId,
      fetchImpl: async (url, init) => {
        const path = String(url)
        calls.push({ url: path, method: init?.method ?? 'GET', body: typeof init?.body === 'string' ? init.body : undefined })
        if (path.includes('/task-artifacts/art_report/content')) return jsonResponse({ content: 'report <script>text</script>', truncated: false, byte_size: 28, encoding: 'utf8' })
        if (path.includes('/files/content')) return jsonResponse({ schema_version: 1, workspace_id: artifactScope.workspaceId, file: { schema_version: 1, path: 'src/app.py', text: 'print("full safe <script>content</script>")', byte_size: 40, truncated: false, encoding: 'utf8', revision: { sha256: 'abc' }, writable: true } })
        if (path.includes('/task-artifacts')) return jsonResponse(artifactsFixture)
        if (path.includes('/tasks/task_artifacts/accept')) return jsonResponse({ result: { task } })
        if (path.includes('/artifacts/art_report/retention')) return jsonResponse({ artifact: { ...artifactsFixture.artifacts[1], retention: 'pinned', row_version: 3 }, disposition: 'pinned' })
        return jsonResponse({})
      },
    })
    const store = new InspectorStore()
    store.setScope(artifactScope)
    act(() => {
      store.openInspectorTab('artifacts')
      root.render(<InspectorHarness store={store} client={client} scope={artifactScope} />)
    })

    expect(await screen.findByText('实现已完成，等待审阅。')).toBeTruthy()
    expect(container.textContent).toContain('+++ b/src/app.py')
    expect(container.querySelector('script')).toBeNull()
    expect(container.textContent).not.toContain('art_patch')
    expect(container.textContent).not.toContain('outcome_artifacts')
    expect(screen.queryByText('在项目文件中打开')).toBeNull()

    // Test toggle to current workspace file content
    await userEvent.setup().click(screen.getByRole('tab', { name: '当前工作区文件' }))
    await waitFor(() => expect(container.textContent).toContain('print("full safe <script>content</script>")'))
    expect(container.querySelector('script')).toBeNull()
    const fileCall = calls.find(call => call.url.includes('/files/content'))
    expect(fileCall).toBeDefined()

    // Test toggle back to diff
    await userEvent.setup().click(screen.getByRole('tab', { name: '变更对比' }))
    expect(container.textContent).toContain('+++ b/src/app.py')

    await userEvent.setup().click(screen.getByRole('button', { name: '接受结果' }))
    await screen.findByText('接受结果')
    const accept = calls.find(call => call.url.includes('/tasks/task_artifacts/accept'))
    expect(accept?.method).toBe('POST')
    expect(accept?.body).toContain('expected_row_version')
    expect(accept?.body).toContain('command_id')

    await userEvent.setup().click(screen.getByRole('button', { name: /审阅报告/ }))
    expect(calls.map(call => call.url)).toContain('/v1/workspaces/ws_artifacts/sessions/se_artifacts/task-artifacts/art_report/content?task_run_id=task_artifacts')
    await waitFor(() => expect(container.textContent).toContain('report <script>text</script>'))
    expect(container.querySelector('script')).toBeNull()
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const create = vi.fn(() => 'blob:report')
    vi.stubGlobal('URL', Object.assign(class extends URL {}, {createObjectURL: create, revokeObjectURL: vi.fn()}))
    try {
      await userEvent.setup().click(screen.getByRole('button', {name:'下载产物'}))
      await waitFor(() => expect(click).toHaveBeenCalledOnce())
      expect(create).toHaveBeenCalledOnce()
      expect(calls.at(-1)?.url).toBe('/v1/workspaces/ws_artifacts/sessions/se_artifacts/task-artifacts/art_report/download?task_run_id=task_artifacts')
    } finally {
      click.mockRestore()
      vi.unstubAllGlobals()
    }
    await userEvent.setup().click(screen.getByRole('button', { name: '固定保留' }))
    const retention = calls.find(call => call.url.includes('/artifacts/art_report/retention'))
    expect(retention?.method).toBe('POST')
    expect(retention?.body).toContain('"expected_row_version":2')
    expect(retention?.body).toContain('"confirmed":true')
  })

  it('reuses safe terminal history and explains missing output without fabricating channels', async () => {
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      workspaceId: terminalScope.workspaceId,
      fetchImpl: async (url) => {
        const path = String(url)
        calls.push({ url: path, method: 'GET', body: undefined })
        if (path.includes('/task-artifacts/art_cmd/content')) return jsonResponse({ content: 'persistent <b>output</b>', truncated: false, byte_size: 24, encoding: 'utf8' })
        if (path.includes('/task-artifacts')) return jsonResponse(terminalFixture)
        return jsonResponse({})
      },
    })
    const store = new InspectorStore()
    store.setScope(terminalScope)
    act(() => {
      store.openInspectorTab('terminal')
      root.render(<InspectorHarness store={store} client={client} scope={terminalScope} />)
    })

    expect(await screen.findByText('历史命令输出 · 2')).toBeTruthy()
    expect(screen.getByText('退出码 0')).toBeTruthy()
    expect(screen.getByText('输出未保存')).toBeTruthy()
    expect(container.querySelector('img')).toBeNull()
    expect(container.textContent).not.toContain('tex_1')

    await userEvent.setup().click(screen.getByRole('button', { name: /第 2 个命令/ }))
    expect(await screen.findByText('旧历史仅保留命令元数据。')).toBeTruthy()

    await userEvent.setup().click(screen.getByRole('button', { name: /第 1 个命令/ }))
    expect(calls.map(call => call.url)).toContain('/v1/workspaces/ws_terminal/sessions/se_terminal/task-artifacts/art_cmd/content?task_run_id=task_terminal')
    await waitFor(() => expect(container.textContent).toContain('persistent <b>output</b>'))
    expect(container.querySelector('b')).toBeNull()

    const filter = screen.getByRole('textbox', { name: '过滤命令输出' })
    await userEvent.setup().type(filter, 'run_command')
    expect(screen.queryByRole('button', { name: /第 1 个命令/ })).toBeNull()
    expect(screen.getByRole('button', { name: /第 2 个命令/ })).toBeTruthy()
  })

  it('auto-updates default A->hide->B->show, keeps pinned A, and deduplicates two active consumers (M08-01/05)', async () => {
    const taskB = { ...task, task_run_id: 'task_B' }
    const fixtureB: TaskArtifactsWire = { ...artifactsFixture, task_run_id: 'task_B', title: '默认任务 B', task: taskB }
    let serverReturnsB = false
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async url => {
        const path = String(url)
        calls.push({ url: path, method: 'GET', body: undefined })
        if (path.includes('task_run_id=task_artifacts')) return jsonResponse(artifactsFixture)
        return jsonResponse(serverReturnsB ? fixtureB : artifactsFixture)
      },
    })
    const store = new InspectorStore()
    store.setScope(artifactScope)
    act(() => {
      store.openInspectorTab('artifacts')
      root.render(<InspectorHarness store={store} client={api} scope={artifactScope} />)
    })
    expect(await screen.findByText('实现任务')).toBeTruthy()
    expect(screen.getByText(/跟随最新证据/)).toBeTruthy()

    // Hide, server default moves to B, show -> automatically updates to B
    act(() => store.setVisible(false))
    serverReturnsB = true
    act(() => store.setVisible(true))
    expect(await screen.findByText('默认任务 B')).toBeTruthy()

    // Explicit pin to A -> remains A even though server default is B
    act(() => store.openInspectorTab('artifacts', { taskRunId: 'task_artifacts' }))
    expect(await screen.findByText('实现任务')).toBeTruthy()
    expect(screen.getByText(/固定在此任务/)).toBeTruthy()

    // Expand source details -> shows full task_run_id and manual refresh
    await userEvent.setup().click(screen.getByRole('button', { name: '来源详情' }))
    expect(container.textContent).toContain('task_artifacts')

    // Return to latest clears all 3 evidence targets and reloads B
    await userEvent.setup().click(screen.getByRole('button', { name: '查看最新任务' }))
    expect(await screen.findByText('默认任务 B')).toBeTruthy()
    expect(store.getState().targets).toEqual({})
  })

  it('deduplicates simultaneous active TaskArtifacts and TerminalOutput consumers and refreshes mutable files without invalidating snapshots (M08-01/05)', async () => {
    let fileText = 'disk v1'
    let artifactContentReads = 0
    let listReads = 0
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async url => {
        const path = String(url)
        calls.push({ url: path, method: 'GET', body: undefined })
        if (path.includes('/files/content')) {
          return jsonResponse({ schema_version: 1, workspace_id: artifactScope.workspaceId, file: { path: 'src/app.py', text: fileText, revision: { sha256: fileText, size: 7, mtime_ns: 0 }, bom: false, newline: 'lf' } })
        }
        if (path.includes('/task-artifacts/art_report/content')) {
          artifactContentReads += 1
          return jsonResponse({ content: 'immutable snapshot body', truncated: false, byte_size: 23, encoding: 'utf8', content_kind: 'text', name: 'report.txt', path: null, mime: 'text/plain', preview: 'text' })
        }
        listReads += 1
        return jsonResponse(artifactsFixture)
      },
    })
    act(() => {
      root.render(
        <>
          <TaskArtifactsInspector active client={api} workspaceId={artifactScope.workspaceId} sessionId={artifactScope.sessionId} />
          <TerminalOutputInspector active client={api} workspaceId={artifactScope.workspaceId} sessionId={artifactScope.sessionId} />
        </>,
      )
    })
    await waitFor(() => expect(screen.getAllByText('实现已完成，等待审阅。').length).toBeGreaterThan(0))
    expect(listReads).toBe(1)

    await userEvent.setup().click(screen.getByRole('tab', { name: '当前工作区文件' }))
    expect(await screen.findByText('disk v1')).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: /审阅报告/ }))
    expect(await screen.findByText('immutable snapshot body')).toBeTruthy()
    expect(artifactContentReads).toBe(1)

    // Refresh task list via source details menu -> mutable file reloads with disk v2 while immutable snapshot stays cached
    fileText = 'disk v2'
    await userEvent.setup().click(screen.getAllByRole('button', { name: '来源详情' })[0])
    await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
    await waitFor(() => expect(listReads).toBe(2))
    await userEvent.setup().click(screen.getByRole('button', { name: /src\/app\.py.*modify/ }))
    await waitFor(() => expect(container.textContent).toContain('disk v2'))
    await userEvent.setup().click(screen.getByRole('button', { name: /审阅报告/ }))
    expect(artifactContentReads).toBe(1)
  })

  it('distinguishes terminal empty states: no commands, filter empty, retention expired, offline, read failure (M08-04)', async () => {
    let mode: 'empty' | 'loaded' | 'expired' | 'fail' = 'empty'
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async () => {
        if (mode === 'fail') return new Response(JSON.stringify({ error: { code: 'unavailable', message: '服务忙' } }), { status: 503 })
        if (mode === 'loaded') return jsonResponse(terminalFixture)
        if (mode === 'expired') {
          return jsonResponse({ ...terminalFixture, command_outputs: [], artifacts: [], availability: 'missing', message: '命令记录已过保留期。' })
        }
        return jsonResponse({ ...terminalFixture, command_outputs: [], artifacts: [], availability: 'empty', message: null })
      },
    })
    const store = new InspectorStore()
    store.setScope(terminalScope)
    act(() => {
      store.openInspectorTab('terminal')
      root.render(<InspectorHarness store={store} client={api} scope={terminalScope} />)
    })
    expect(await screen.findByText('本次暂无命令')).toBeTruthy()
    expect(screen.queryByRole('textbox', { name: '过滤命令输出' })).toBeNull()

    mode = 'loaded'
    await userEvent.setup().click(screen.getByRole('button', { name: '来源详情' }))
    await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
    const filter = await screen.findByRole('textbox', { name: '过滤命令输出' })
    await userEvent.setup().type(filter, 'nope')
    expect(await screen.findByText(/筛选无匹配/)).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: '清除筛选' }))

    expect(screen.getByRole('region', { name: '历史命令输出' })).toBeTruthy()
    mode = 'expired'
    await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
    expect(await screen.findByText(/记录已过保留期/)).toBeTruthy()
    expect(screen.queryByRole('textbox', { name: '过滤命令输出' })).toBeNull()

    const offlineActivity = new ActivityStore(api, terminalScope.workspaceId, terminalScope.sessionId)
    await offlineActivity.start(Promise.resolve(null))
    try {
      mode = 'empty'
      act(() => {
        root.render(<InspectorHarness store={store} client={api} scope={terminalScope} activityStore={offlineActivity} />)
      })
      await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
      expect(await screen.findByText(/实时输出已断开/)).toBeTruthy()
      expect(screen.queryByRole('textbox', { name: '过滤命令输出' })).toBeNull()
    } finally {
      offlineActivity.stop()
    }

    mode = 'fail'
    await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
    expect((await screen.findByRole('alert')).textContent).toContain('读取失败')
    expect(screen.getAllByText(/未更新/).length).toBeGreaterThan(0)
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
  })

  it('handles workflow root, node target, late A response after switch to B, pinned A submit, and removed target disabling writes (M08-01)', async () => {
    const submitted: Array<{ taskId: string; url: string }> = []
    let releaseSlowA!: (v: Response) => void
    const fixtureA: TaskArtifactsWire = {
      ...artifactsFixture,
      task_run_id: 'task_slow_a',
      title: '任务 A（完成待验收）',
      task: { ...task, task_run_id: 'task_slow_a', status: 'ready_for_acceptance' },
    }
    const fixtureWf: TaskArtifactsWire = {
      ...artifactsFixture,
      task_run_id: 'task_wf_node',
      workflow_run_id: 'wf_root_1',
      node_run_id: 'node_sub_1',
      title: '工作流节点 B',
      task: { ...task, task_run_id: 'task_wf_node', status: 'ready_for_acceptance' },
    }
    let goneFail = false
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (url, init) => {
        const path = String(url)
        calls.push({ url: path, method: init?.method ?? 'GET', body: undefined })
        if ((init?.method ?? 'GET') === 'POST') {
          const m = /\/tasks\/([^/]+)\//.exec(path)
          submitted.push({ taskId: m?.[1] ?? 'unknown', url: path })
          return jsonResponse({
            schema_version: 1,
            workspace_id: artifactScope.workspaceId,
            session_id: artifactScope.sessionId,
            task: { ...fixtureA.task!, status: 'accepted' },
          })
        }
        if (path.includes('task_run_id=task_slow_a')) {
          return new Promise<Response>(resolve => { releaseSlowA = resolve })
        }
        if (path.includes('workflow_run_id=wf_root_1') && path.includes('node_run_id=node_sub_1')) {
          return jsonResponse(fixtureWf)
        }
        if (path.includes('workflow_run_id=wf_root_1')) {
          return jsonResponse({ ...fixtureWf, node_run_id: null, title: '工作流根任务' })
        }
        if (path.includes('task_run_id=task_gone')) {
          if (goneFail) return new Response(JSON.stringify({ error: { code: 'not_found', message: '目标任务已被移除。' } }), { status: 404 })
          return jsonResponse({ ...fixtureA, task_run_id: 'task_gone', title: '可移除任务', task: { ...fixtureA.task!, task_run_id: 'task_gone' } })
        }
        return jsonResponse({ ...fixtureWf, task_run_id: 'task_latest', title: '最新默认任务' })
      },
    })
    const store = new InspectorStore()
    store.setScope(artifactScope)
    act(() => {
      store.openInspectorTab('artifacts', { taskRunId: 'task_slow_a' })
      root.render(<InspectorHarness store={store} client={api} scope={artifactScope} />)
    })

    // Switch quickly to workflow root before slow A resolves, then resolve slow A late -> B stays rendered
    act(() => store.openInspectorTab('artifacts', { workflowRunId: 'wf_root_1' }))
    expect(await screen.findByText('工作流根任务')).toBeTruthy()
    await act(async () => { releaseSlowA(jsonResponse(fixtureA)) })
    expect(screen.getByText('工作流根任务')).toBeTruthy()
    expect(screen.queryByText('任务 A（完成待验收）')).toBeNull()

    // Switch to workflow node target -> renders node target IDs cleanly
    act(() => store.openInspectorTab('artifacts', { workflowRunId: 'wf_root_1', nodeRunId: 'node_sub_1' }))
    expect(await screen.findByText('工作流节点 B')).toBeTruthy()

    // Pin A and resolve it -> outcome button submits A (not latest B)
    act(() => store.openInspectorTab('artifacts', { taskRunId: 'task_slow_a' }))
    await act(async () => { releaseSlowA(jsonResponse(fixtureA)) })
    expect(await screen.findByText('任务 A（完成待验收）')).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: '接受结果' }))
    await waitFor(() => expect(submitted.some(s => s.taskId === 'task_slow_a')).toBe(true))
    expect(submitted.some(s => s.taskId !== 'task_slow_a')).toBe(false)

    // Pinned target removed on refresh (404) -> disables retained writes and exposes 查看最新任务
    act(() => store.openInspectorTab('artifacts', { taskRunId: 'task_gone' }))
    expect(await screen.findByText('可移除任务')).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: /审阅报告/ }))
    expect(await screen.findByRole('button', { name: '固定保留' })).toBeTruthy()
    goneFail = true
    await userEvent.setup().click(screen.getByRole('button', { name: '来源详情' }))
    await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
    expect(await screen.findByText(/目标任务已被移除/)).toBeTruthy()
    expect((screen.getByRole('button', { name: '接受结果' }) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByRole('button', { name: '固定保留' }) as HTMLButtonElement).disabled).toBe(true)
    await userEvent.setup().click(screen.getByRole('button', { name: '查看最新任务' }))
    expect(await screen.findByText('最新默认任务')).toBeTruthy()
  })

  it('orders result and acceptance actions before folded accounting details without fabricating links', async () => {
    const withAccounting: TaskArtifactsWire = {
      ...artifactsFixture,
      files: [],
      artifacts: [],
      accounting: {
        schema_version: 1,
        root_task_run_id: task.task_run_id,
        inventory_complete: false,
        observed_requests: 1,
        complete_usage_requests: 0,
        usage_complete: false,
        known_total_tokens_lower_bound: null,
        requests_by_purpose: { agent: 1 },
        task_wall_seconds: null,
        cost_scope: 'product_model',
        excluded_cost_scopes: [],
        reported_cost: {
          schema_version: 1,
          availability: 'unavailable',
          observed_requests: 0,
          expected_requests: null,
          amounts: [],
        },
      },
    }
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async () => jsonResponse(withAccounting),
    })
    act(() => {
      root.render(
        <TaskArtifactsInspector
          active
          client={api}
          workspaceId={artifactScope.workspaceId}
          sessionId={artifactScope.sessionId}
        />,
      )
    })
    const acceptBtn = await screen.findByRole('button', { name: '接受结果' })
    const summaryText = await screen.findByText('实现已完成，等待审阅。')
    const accountingSummary = screen.getByText('用量不完整 · 详情')
    expect(Boolean(summaryText.compareDocumentPosition(acceptBtn) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
    expect(Boolean(acceptBtn.compareDocumentPosition(accountingSummary) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
    expect(screen.queryByRole('region', { name: '文件变化' })).toBeNull()
    expect(screen.queryByRole('region', { name: '登记产物与报告' })).toBeNull()
  })
})
