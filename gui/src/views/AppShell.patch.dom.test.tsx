// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import App from '../App'
import { ApiError, type ApiClient } from '../api/client'
import type { RunViewWire, WorkflowDefinitionSourceWire } from '../api/types'
import { NavigationStore } from '../state/navigation'
import { SyncStore } from '../state/sync'
import { AppShell } from './AppShell'

vi.mock('./ChatWorkspace', () => ({
  ChatWorkspace: ({onWorkflowEdit}: {onWorkflowEdit: (run: RunViewWire['run'], view: RunViewWire) => void}) =>
    <div>
      <button type="button" onClick={() => onWorkflowEdit(oldA.run, oldA)}>open A</button>
      <button type="button" onClick={() => onWorkflowEdit(firstB.run, firstB)}>open B</button>
    </div>
}))
vi.mock('./Sidebar', () => ({
  WorkspaceSidebar: ({onNavigate, onSwitchWorkspace}: {
    onNavigate: (location: unknown) => void
    onSwitchWorkspace: (workspaceId: string) => void
  }) => <div>
    <button type="button" onClick={() => onNavigate({kind: 'settings', section: 'providers'})}>open settings</button>
    <button type="button" onClick={() => onSwitchWorkspace('ws_other')}>switch workspace</button>
  </div>
}))
vi.mock('./settings/LazySettingsPage', () => ({ LazySettingsPage: () => <div>settings page</div> }))
vi.mock('./WorkflowEditor', () => ({
  WorkflowEditor: ({source, onChange}: {source: WorkflowDefinitionSourceWire, onChange: (source: WorkflowDefinitionSourceWire) => void}) =>
    <input aria-label="patch title" value={source.name} onChange={event => onChange({...source, name: event.target.value})}/>
}))

function view(id: string, rowVersion: number): RunViewWire {
  return {
    run: { workflow_run_id: id, workflow_revision_id: id.replace('wrun_', 'wrev_'), status: 'paused', row_version: rowVersion },
    revision: { name: id, nodes: [], edges: [] },
    nodes: [],
  } as unknown as RunViewWire
}
const oldA = view('wrun_a', 1)
const newA = view('wrun_a', 2)
const firstB = view('wrun_b', 1)

function harness() {
  vi.stubGlobal('matchMedia', () => ({
    matches: false, addEventListener: () => {}, removeEventListener: () => {},
  }))
  let resolve!: (v: RunViewWire) => void
  const pending = new Promise<RunViewWire>(done => { resolve = done })
  const getRunView = vi.fn(() => pending)
  const validatePatch = vi.fn(async () => ({valid: false, diagnostics: []}))
  const client = {listAgentDefinitions: async () => [], editorCatalogs: async () => ({contracts: []}),
    getRunView, validatePatch} as unknown as ApiClient
  const sync = new SyncStore({client, token: ''})
  sync.rememberRunSummaries([newA.run])
  const navigation = new NavigationStore('#/chat')
  render(<AppShell client={client} store={sync} sidebarStore={{} as never} navigation={navigation}
    workspaceId="ws_test" selectedSessionId="ses_test" theme="light" onThemeChange={() => {}}
    onSelectSession={() => {}} onSwitchWorkspace={() => {}} onCreateSession={async () => {}}/>)
  return { navigation, getRunView, resolve, validatePatch }
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  sessionStorage.clear()
  window.history.replaceState(null, '', '#/chat')
})

it('ignores an open request that finishes after leaving chat', async () => {
  const { navigation, getRunView, resolve } = harness()
  fireEvent.click(screen.getByRole('button', {name: 'open A'}))
  expect(getRunView).toHaveBeenCalledWith('wrun_a')
  fireEvent.click(screen.getByRole('button', {name: 'open settings'}))
  await screen.findByText('settings page')
  await act(async () => { resolve(newA) })
  expect(navigation.getState().location).toEqual({kind: 'settings', section: 'providers'})
  expect(screen.queryByLabelText('patch title')).toBeNull()
})

it('ignores the response during a browser history change before the hash listener runs', async () => {
  const { navigation, resolve } = harness()
  fireEvent.click(screen.getByRole('button', {name: 'open A'}))
  window.history.replaceState(null, '', '#/settings/providers')
  await act(async () => { resolve(newA) })
  expect(window.location.hash).toBe('#/settings/providers')
  expect(navigation.getState().location).toEqual({kind: 'chat'})
  expect(screen.queryByLabelText('patch title')).toBeNull()
})

it('keeps B edits and preview scope when the older A request finishes', async () => {
  const { navigation, getRunView, resolve, validatePatch } = harness()
  fireEvent.click(screen.getByRole('button', {name: 'open A'}))
  expect(getRunView).toHaveBeenCalledWith('wrun_a')
  fireEvent.click(screen.getByRole('button', {name: 'open B'}))
  const input = await screen.findByLabelText<HTMLInputElement>('patch title')
  expect(input.value).toBe('wrun_b')
  fireEvent.change(input, {target: {value: 'Unsaved patch change'}})
  expect(navigation.hasDirtyGuards()).toBe(true)
  await act(async () => { resolve(newA) })
  expect(navigation.getState().location).toMatchObject({kind: 'patch', runId: 'wrun_b'})
  expect((await screen.findByLabelText<HTMLInputElement>('patch title')).value).toBe('Unsaved patch change')
  expect(screen.queryByText('放弃未应用的补丁编辑？')).toBeNull()
  await act(async () => { fireEvent.click(screen.getByRole('button', {name: '预览后续步骤调整'})) })
  expect(validatePatch).toHaveBeenCalledWith(expect.objectContaining({parent_run_id: 'wrun_b'}))
})

it('keeps the patch open when the chat draft blocks a workspace switch', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: false, addEventListener: () => {}, removeEventListener: () => {},
  }))
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.endsWith('/meta')) return Response.json({workspace_id: 'ws_test', instance_id: 'core_test'})
    if (url.endsWith('/workspaces')) return Response.json({
      items: [{workspace_id: 'ws_test', available: true}, {workspace_id: 'ws_other', available: true}],
      revision: 1,
    })
    if (url.endsWith('/agent-definitions')) return Response.json({agent_definitions: []})
    if (url.endsWith('/editor/catalogs')) return Response.json({contracts: []})
    return Response.json({}, {status: 404})
  })
  const veto = vi.fn((event: Event) => event.preventDefault())
  window.addEventListener('morrow:before-workspace-switch', veto)
  try {
    render(<App />)
    fireEvent.click(await screen.findByRole('button', {name: 'open B'}))
    const input = await screen.findByLabelText<HTMLInputElement>('patch title')
    fireEvent.change(input, {target: {value: 'unsaved patch'}})
    await act(async () => fireEvent.click(screen.getByRole('button', {name: 'switch workspace'})))
    expect(veto).toHaveBeenCalledOnce()
    expect(window.location.hash).toBe('#/review/wrun_b')
    expect(screen.queryByText('放弃未应用的补丁编辑？')).toBeNull()
    expect(screen.getByLabelText<HTMLInputElement>('patch title').value).toBe('unsaved patch')
  } finally {
    window.removeEventListener('morrow:before-workspace-switch', veto)
  }
})

it('loads a cold review bookmark once as the default chat selection arrives', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: false, addEventListener: () => {}, removeEventListener: () => {},
  }))
  const catalog = vi.fn(async () => [])
  let resolveView!: (result: RunViewWire) => void
  const getRunView = vi.fn(() => new Promise<RunViewWire>(resolve => { resolveView = resolve }))
  const client = {listAgentDefinitions: catalog, editorCatalogs: async () => ({contracts: []}),
    getRunView} as unknown as ApiClient
  const sync = new SyncStore({client, token: ''})
  const navigation = new NavigationStore('#/review/wrun_a')
  const shell = (selectedSessionId: string | null) => <AppShell client={client} store={sync}
    sidebarStore={{} as never} navigation={navigation} workspaceId="ws_test" selectedSessionId={selectedSessionId}
    theme="light" onThemeChange={() => {}} onSelectSession={() => {}} onSwitchWorkspace={() => {}} onCreateSession={async () => {}} />
  const {rerender} = render(shell(null))
  expect(getRunView).toHaveBeenCalledOnce()
  rerender(shell('ses_default'))
  await act(async () => resolveView(oldA))
  const input = await screen.findByLabelText<HTMLInputElement>('patch title')
  fireEvent.change(input, {target: {value: 'Unsaved bookmark edit'}})
  rerender(shell('ses_restored'))
  expect(screen.getByLabelText('patch title')).toBe(input)
  expect(input.value).toBe('Unsaved bookmark edit')
  expect(getRunView).toHaveBeenCalledOnce()
  expect(catalog).toHaveBeenCalledOnce()
})

it('shows transient cold-bookmark failure with retry recovery and preserves late-response guard', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: false, addEventListener: () => {}, removeEventListener: () => {},
  }))
  let rejectFirst!: (reason: unknown) => void
  let resolveSecond!: (view: RunViewWire) => void
  const getRunView = vi.fn()
    .mockImplementationOnce(() => new Promise<RunViewWire>((_resolve, reject) => { rejectFirst = reject }))
    .mockImplementationOnce(() => new Promise<RunViewWire>(resolve => { resolveSecond = resolve }))
  const client = {
    listAgentDefinitions: async () => [],
    editorCatalogs: async () => ({ contracts: [] }),
    getRunView,
  } as unknown as ApiClient
  const sync = new SyncStore({ client, token: '' })
  const navigation = new NavigationStore('#/review/wrun_a')
  render(
    <AppShell
      client={client}
      store={sync}
      sidebarStore={{} as never}
      navigation={navigation}
      workspaceId="ws_test"
      selectedSessionId="ses_test"
      theme="light"
      onThemeChange={() => {}}
      onSelectSession={() => {}}
      onSwitchWorkspace={() => {}}
      onCreateSession={async () => {}}
    />,
  )

  await act(async () => {
    rejectFirst(new ApiError(503, 'unavailable', '服务暂时不可用'))
  })
  expect(await screen.findByText('暂时无法读取运行计划')).toBeTruthy()
  expect(screen.queryByText('无法读取这次运行。')).toBeNull()
  expect(screen.queryByRole('button', { name: '返回' })).toBeNull()
  expect(screen.getByRole('button', { name: '← 返回对话' })).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: '重试读取' }))
  expect((screen.getByRole('button', { name: '正在重试…' }) as HTMLButtonElement).disabled).toBe(true)
  await act(async () => { resolveSecond(oldA) })
  expect((await screen.findByLabelText<HTMLInputElement>('patch title')).value).toBe('wrun_a')
  expect(getRunView).toHaveBeenCalledTimes(2)
})

it('distinguishes missing, auth, cross-workspace, generic forbidden, and mismatched-ownership cold bookmarks without duplicate back buttons or retry', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: false, addEventListener: () => {}, removeEventListener: () => {},
  }))
  const cases = [
    {
      name: '404 missing',
      runId: 'wrun_missing',
      getRunView: async () => { throw new ApiError(404, 'not_found', 'not found') },
      expectedTitle: '运行链接已失效或不存在',
      expectedHint: '未找到对应的运行记录',
      forbiddenPhrases: ['不属于当前工作区'],
    },
    {
      name: '410 gone',
      runId: 'wrun_gone',
      getRunView: async () => { throw new ApiError(410, 'gone', 'gone') },
      expectedTitle: '运行链接已失效或不存在',
      expectedHint: '未找到对应的运行记录',
      forbiddenPhrases: ['不属于当前工作区'],
    },
    {
      name: '401 unauthorized',
      runId: 'wrun_unauth',
      getRunView: async () => { throw new ApiError(401, 'unauthorized', 'unauthorized') },
      expectedTitle: '当前无权查看该运行',
      expectedHint: '访问凭据无效或无权限查看该运行',
      forbiddenPhrases: ['不属于当前工作区'],
    },
    {
      name: '403 cross_workspace',
      runId: 'wrun_cross_ws',
      getRunView: async () => { throw new ApiError(403, 'cross_workspace', 'cross workspace') },
      expectedTitle: '当前工作区无法查看该运行',
      expectedHint: '该运行不属于当前工作区',
      forbiddenPhrases: [],
    },
    {
      name: '403 forbidden',
      runId: 'wrun_forbidden',
      getRunView: async () => { throw new ApiError(403, 'forbidden', 'forbidden') },
      expectedTitle: '当前无法查看该运行',
      expectedHint: '核对当前项目或访问权限',
      forbiddenPhrases: ['当前工作区无法查看', '不属于当前工作区'],
    },
    {
      name: '403 read_only',
      runId: 'wrun_readonly',
      getRunView: async () => { throw new ApiError(403, 'read_only', 'read only') },
      expectedTitle: '当前无法查看该运行',
      expectedHint: '核对当前项目或访问权限',
      forbiddenPhrases: ['当前工作区无法查看', '不属于当前工作区'],
    },
    {
      name: 'mismatched run ownership',
      runId: 'wrun_expected',
      getRunView: async () => view('wrun_other', 1),
      expectedTitle: '当前无法查看该运行',
      expectedHint: '核对当前项目或访问权限',
      forbiddenPhrases: ['当前工作区无法查看', '不属于当前工作区'],
    },
  ]

  for (const item of cases) {
    const client = {
      listAgentDefinitions: async () => [],
      editorCatalogs: async () => ({ contracts: [] }),
      getRunView: vi.fn(item.getRunView),
    } as unknown as ApiClient
    const sync = new SyncStore({ client, token: '' })
    const navigation = new NavigationStore(`#/review/${item.runId}`)
    render(
      <AppShell
        client={client}
        store={sync}
        sidebarStore={{} as never}
        navigation={navigation}
        workspaceId="ws_test"
        selectedSessionId="ses_test"
        theme="light"
        onThemeChange={() => {}}
        onSelectSession={() => {}}
        onSwitchWorkspace={() => {}}
        onCreateSession={async () => {}}
      />,
    )

    const status = await screen.findByRole('status', { name: '运行计划读取状态' })
    expect(status.textContent, item.name).toContain(item.expectedTitle)
    expect(status.textContent, item.name).toContain(item.expectedHint)
    for (const phrase of item.forbiddenPhrases) {
      expect(status.textContent, item.name).not.toContain(phrase)
    }
    expect(screen.queryByRole('button', { name: '重试读取' }), item.name).toBeNull()
    expect(screen.queryByRole('button', { name: '返回' }), item.name).toBeNull()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '← 返回对话' }))
    })
    expect(navigation.getState().location, item.name).toEqual({ kind: 'chat' })
    cleanup()
  }
})

it('ignores a late cold-bookmark failure or result after leaving the review route or replacing browser hash', async () => {
  vi.stubGlobal('matchMedia', () => ({
    matches: false, addEventListener: () => {}, removeEventListener: () => {},
  }))
  let rejectPending!: (reason: unknown) => void
  let resolvePending!: (v: RunViewWire) => void
  const getRunView = vi.fn()
    .mockImplementationOnce(() => new Promise<RunViewWire>((_res, rej) => { rejectPending = rej }))
    .mockImplementationOnce(() => new Promise<RunViewWire>(res => { resolvePending = res }))
  const client = {
    listAgentDefinitions: async () => [],
    editorCatalogs: async () => ({ contracts: [] }),
    getRunView,
  } as unknown as ApiClient
  const sync = new SyncStore({ client, token: '' })
  const navigation = new NavigationStore('#/review/wrun_a')
  render(
    <AppShell
      client={client}
      store={sync}
      sidebarStore={{} as never}
      navigation={navigation}
      workspaceId="ws_test"
      selectedSessionId="ses_test"
      theme="light"
      onThemeChange={() => {}}
      onSelectSession={() => {}}
      onSwitchWorkspace={() => {}}
      onCreateSession={async () => {}}
    />,
  )

  fireEvent.click(screen.getByRole('button', { name: 'open settings' }))
  await screen.findByText('settings page')
  await act(async () => {
    rejectPending(new ApiError(404, 'not_found', 'late error'))
  })
  expect(navigation.getState().location).toEqual({ kind: 'settings', section: 'providers' })
  expect(screen.queryByText('运行链接已失效或不存在')).toBeNull()

  await act(async () => {
    await navigation.navigate({ kind: 'patch', runId: 'wrun_a' })
  })
  window.history.replaceState(null, '', '#/chat')
  await act(async () => {
    resolvePending(oldA)
  })
  expect(window.location.hash).toBe('#/chat')
  expect(screen.queryByLabelText('patch title')).toBeNull()
})
