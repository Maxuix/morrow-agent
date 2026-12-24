// @vitest-environment jsdom
import concurrentSnapshot from '../parallel-fixtures/workflow-control-http.json'
import isolatedApproval from '../parallel-fixtures/workflow-origin-approval-http.json'
import App from '../App'
import { StrictMode, useLayoutEffect } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../api/client'
import type { ChatCapabilities, InteractionInput, TaskAcceptanceCandidate } from '../api/chat'
import type { ApprovalWire, ControlTargetWire, PlanWorkflowRequestWire, SessionWire, TaskRunWire } from '../api/types'
import { DraftStorage, MAX_DRAFTS, OutboxStorage } from '../state/chat'
import { PendingOperationsStore } from '../state/pendingOperations'
import { SafeStorage } from '../state/storage'
import { commandId } from './lib/editor'
import { ChatWorkspace } from './ChatWorkspace'
import { DraftSession } from './chat/DraftSession'
import { SyncStore } from '../state/sync'

const capabilities: ChatCapabilities = {
  interaction_protocol_version: 1,
  workspace_id: 'ws_1',
  features: {},
  limits: {text_chars: 8000},
  execution_ready: true,
}
const workflowCapabilities: ChatCapabilities = {...capabilities, task_workflow: {
  schema: 1, planning: true, start: true, control: true, pause: true, change: true, apply_change: true, resume: true, repair: true,
}}

const created: SessionWire = {
  session_id: 'ses_first_prompt',
  lifecycle: 'active',
  health: 'ok',
  created_at: '2026-09-16T00:00:00Z',
  updated_at: '2026-09-16T00:00:00Z',
  current_task_run_id: null,
  parent_session_id: null,
}

const model = {provider_id: 'demo', model_id: 'demo'}
const settings = {model, generation: null, permission: 'manual'}
const documentSettings = {settings, revision: 1}
const settingsResponse = () => Response.json({
  effective: settings,
  sources: {},
  documents: {session: documentSettings, workspace: documentSettings, global: documentSettings},
  permission_presets: [{preset: 'manual', label: '普通写入与命令直接执行', available: true}],
})
const providerResponse = () => Response.json({providers:[{provider_id:'demo',credential_status:'unchecked',models:[{model_id:'demo'}]}]})

function storage() {
  const values = new Map<string, string>()
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value) },
    removeItem: (key: string) => { values.delete(key) },
  }
}

describe('local conversation drafts', () => {
  let root: Root
  let container: HTMLDivElement

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    sessionStorage.clear()
  })

  it('opens the shared destinations without creating a session or losing the draft', async () => {
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async input =>
      String(input).endsWith('/providers') ? providerResponse() : settingsResponse()})
    const navigate = vi.fn()
    const persist = vi.fn(async () => created)
    const user = userEvent.setup()
    await act(async () => root.render(<DraftSession client={client} workspace="ws_1" draftId="draft_menu"
      capabilities={workflowCapabilities} drafts={new DraftStorage(sessionStorage)} onPersistSession={persist}
      onNavigate={navigate} onSelectSession={() => {}} onSessionUpserted={() => {}} />))
    const input = screen.getByLabelText('消息输入')
    await user.type(input, '/')
    expect(screen.getByRole('button', {name: /会话与队列状态.*发送首条消息后可用/})).toHaveProperty('disabled', true)
    for (const [name, location] of [
      ['/tools', {kind: 'tools', section: 'catalog'}],
      ['/skills', {kind: 'tools', section: 'skills'}],
      ['/mcp', {kind: 'tools', section: 'mcp'}],
      ['/workflows', {kind: 'editor', target: 'workflows'}],
    ] as const) {
      fireEvent.change(input, {target: {value: name}})
      fireEvent.keyDown(input, {key: 'Enter'})
      expect(navigate).toHaveBeenLastCalledWith(location, {kind:'chat'})
      expect(input).toHaveProperty('value', '')
    }
    await user.type(input, '保留草稿')
    await user.click(screen.getByRole('button', {name: '添加内容'}))
    await user.click(screen.getByRole('menuitem', {name: /工具目录/}))
    expect(input).toHaveProperty('value', '保留草稿')
    expect(persist).not.toHaveBeenCalled()
  })

  it('keeps draft and flags missing model even when another unconfigured provider exists', async () => {
    const staleModel = {provider_id: 'old', model_id: 'm1'}
    const staleDoc = {settings: {model: staleModel, generation: null, permission: 'manual'}, revision: 1}
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async input => {
      if (String(input).endsWith('/providers')) {
        return Response.json({
          revision: 1, active_model: null, adapters: [], presets: [],
          providers: [{provider_id: 'other', adapter: 'openai', base_url: 'https://x.test', credential_status: 'missing', last_test: null, models: []}],
        })
      }
      return Response.json({
        effective: staleDoc.settings,
        sources: {model: {scope: 'workspace', revision: 1}},
        documents: {session: {settings: {model: null, generation: null, permission: null}, revision: 1}, workspace: staleDoc, global: staleDoc},
        permission_presets: [{preset: 'manual', label: '手动确认', available: true}],
      })
    }})
    const drafts = new DraftStorage(sessionStorage)
    drafts.write('ws_1', 'draft_stale', '保留断线与换模型前的草稿')
    const user = userEvent.setup()
    const onSettings = vi.fn()
    await act(async () => root.render(<DraftSession client={client} workspace="ws_1" draftId="draft_stale"
      capabilities={capabilities} drafts={drafts} onPersistSession={async () => created}
      onSettings={onSettings} onSelectSession={() => {}} onSessionUpserted={() => {}} />))
    await screen.findByText(/原模型「old \/ m1」不可用/)
    expect(screen.getByLabelText<HTMLTextAreaElement>('消息输入').value).toBe('保留断线与换模型前的草稿')
    expect(screen.getByRole('button', {name: '发送'})).toHaveProperty('disabled', true)
    expect(screen.getByTitle('首轮模型与思考程度').textContent).toContain('不可用')
    await user.click(screen.getByRole('button', {name: '连接模型'}))
    expect(onSettings).toHaveBeenCalledTimes(1)
  })

  it.each(['enabled', 'normal mount', 'disabled', 'unknown schema', 'missing cursor', 'wrong session', 'unsupported', 'failed', 'unauthorized'] as const)(
    'shares a mount snapshot while keeping independent subscriptions (%s)', async mode => {
    const activity = mode === 'enabled' || mode === 'normal mount'
    const snapshots: string[] = []
    const approvalRequests: string[] = []
    const subscriptions: unknown[] = []
    const sockets: SessionSocket[] = []
    let recover!: (response: Response) => void
    const recovery = new Promise<Response>(resolve => { recover = resolve })
    let recoveryRequests = 0
    let holdOldSnapshot = false
    let finishOldSnapshot: (() => void) | undefined
    class SessionSocket {
      onopen: (() => void) | null = null
      onmessage: ((event: {data: string}) => void) | null = null
      onclose: (() => void) | null = null
      closed = false
      constructor() { sockets.push(this); queueMicrotask(() => this.onopen?.()) }
      send(text: string) { subscriptions.push(JSON.parse(text)) }
      close() { this.closed = true }
    }
    vi.stubGlobal('WebSocket', SessionSocket)
    const fetchImpl: typeof fetch = async input => {
      const url = String(input)
      if (url.includes('/approvals?')) approvalRequests.push(url)
      const workspaceId = url.includes('/ws_2/') ? 'ws_2' : 'ws_1'
      if (url.endsWith('/capabilities')) return Response.json({...capabilities,
        workspace_id: workspaceId, features: {chat:{available:true}}, activity_stream: mode === 'disabled' ? undefined : {schema: mode === 'unknown schema' ? 2 : 1},
      })
      if (url.includes('/snapshot')) {
        const extended = url.includes('activity_schema')
        snapshots.push(extended ? 'extended' : 'plain')
        if (mode === 'unauthorized') return new Response(null, {status:401})
        if (extended && mode === 'unsupported') return new Response(null, {status:400})
        if (extended && mode === 'failed') return new Response(null, {status:503})
        if (holdOldSnapshot && workspaceId === 'ws_1') {
          await new Promise<void>(resolve => {finishOldSnapshot = resolve})
        }
        return Response.json({
          session: extended && mode === 'wrong session' ? {...created, session_id:'wrong'} : created,
          stream_epoch:'chat', sequence:5, event_cursor:23, draft:null,
          timeline:{items:[{item_id:'history', kind:'assistant_message', workspace_id:workspaceId,
            session_id:created.session_id, order_key:[1,1,1,'history'], revision:1,
            source:{}, content:workspaceId === 'ws_1' ? '持久历史' : '新工作区历史', content_ref:null}], next_cursor:null},
          queue:{items:[], revision:1, paused:false},
          ...(extended && mode !== 'missing cursor' ? {activity_epoch:'activity', activity_sequence:17, activities:[]} : {}),
        })
      }
      if (url.endsWith('/activities')) { recoveryRequests++; return recovery }
      if (url.endsWith('/computer-use/settings')) return new Response(null, {status:404})
      if (url.endsWith('/settings')) return Response.json({
        ...await settingsResponse().json(), sources:{model:{scope:'session'}, permission:{scope:'session'}},
      })
      if (url.endsWith('/providers')) return providerResponse()
      if (url.includes('/workflow-interactions')) return Response.json({items:[], next_cursor:null})
      return new Response(null, {status:404})
    }
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl})
    const store = new SyncStore({client, token:''})
    const view = (workspaceId: string, api = client, sync = store) => <ChatWorkspace key={workspaceId}
        client={api} store={sync} workspaceId={workspaceId} cursor={0} selected={created.session_id} onSelectSession={() => {}}
        onCreateSession={async () => {}} onSessionUpserted={() => {}} onSettings={() => {}}
        onWorkflowEdit={() => {}} onNavigate={() => {}} />
    try {
      const firstView = view('ws_1')
      await act(async () => root.render(mode === 'normal mount' ? firstView : <StrictMode>{firstView}</StrictMode>))
      if (mode === 'unauthorized') await screen.findByRole('button', {name:'重新连接'})
      else await screen.findByText('持久历史')
      expect(approvalRequests).toEqual([])
      const chatSubscription = {type:'subscribe', stream_epoch:'chat', after_sequence:5}
      const activitySubscription = {type:'subscribe', stream_epoch:'activity', after_sequence:17, activity_schema:1}
      const initialRequests = [...snapshots]
      console.info('B5 startup requests', mode, initialRequests.join(','))
      if (mode === 'unauthorized') {
        expect(screen.getByRole('button', {name:'重新连接'})).toBeTruthy()
        expect(subscriptions).toEqual([])
        expect(initialRequests).toEqual(['extended'])
        return
      }
      expect(subscriptions).toEqual([chatSubscription])
      expect(initialRequests).toEqual(activity ? ['extended']
        : mode === 'disabled' || mode === 'unknown schema' ? ['plain'] : ['extended','plain'])
      expect(recoveryRequests).toBe(activity ? 1 : 0)
      await act(async () => recover(Response.json({items:[], truncated:false})))
      expect(subscriptions).toEqual(activity
        ? [chatSubscription, activitySubscription] : [chatSubscription])
      const mounted = [...sockets]
      await act(async () => { window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true})) })
      expect(mounted.every(socket => socket.closed && !socket.onopen && !socket.onmessage && !socket.onclose)).toBe(true)
      await act(async () => { window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true})) })
      expect(snapshots).toEqual([...initialRequests, ...initialRequests])
      expect(sockets.slice(mounted.length)).toHaveLength(mounted.length)
      if (mode === 'enabled') {
        const activeSockets = sockets.slice(mounted.length)
        holdOldSnapshot = true
        await act(async () => {
          window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))
          window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))
        })
        expect(finishOldSnapshot).toBeDefined()
        const otherClient = new ApiClient({baseUrl:'', token:'', workspaceId:'ws_2', fetchImpl})
        const otherStore = new SyncStore({client:otherClient, token:''})
        await act(async () => root.render(<StrictMode>{view('ws_2', otherClient, otherStore)}</StrictMode>))
        expect(await screen.findByText('新工作区历史')).toBeTruthy()
        expect(activeSockets.every(socket => socket.closed)).toBe(true)
        expect(sockets).toHaveLength(3 * mounted.length)
        expect(snapshots).toEqual(['extended', 'extended', 'extended', 'extended'])
        await act(async () => finishOldSnapshot?.())
        expect(screen.queryByText('持久历史')).toBeNull()
        expect(sockets).toHaveLength(3 * mounted.length)
      }
    } finally {
      act(() => root.render(null))
      store.stop()
      vi.unstubAllGlobals()
    }
  })

  it.each([true, false])('handles one isolated approval and its result, activity stream = %s', async activity => {
    const session = isolatedApproval.session as SessionWire
    const run = isolatedApproval.snapshot.workflow_runs[0]!
    const approval = {...isolatedApproval.snapshot.pending_approvals[0]!,
      origin_session_id: session.session_id, expires_at: '2099-01-01T00:00:00Z'} as ApprovalWire
    const unrelated = {...session, session_id: 'ses_fork', current_task_run_id: null, parent_session_id: session.session_id}
    const unknown = {...approval, approval_id: 'apr_unknown', workflow_run_id: 'wrun_unknown',
      origin_session_id: undefined}
    const target = (isolatedApproval.acceptance_tasks as TaskAcceptanceCandidate[])
      .find(option => option.task.task_run_id === run.root_task_run_id)!
    const ordinary = isolatedApproval.current_task as TaskRunWire
    const resultItem = {item_id:'result_history', kind:'assistant_message', workspace_id:'ws_1',
      session_id:session.session_id, order_key:[1,1,1,'result_history'], revision:1,
      source:{task_run_id:target.task.task_run_id}, content:'历史工作流任务', content_ref:null}
    let selected: SessionWire = unrelated
    let includeRun = true
    let settled = false
    let taskStatus = target.task.status
    let rootVersion = target.task.row_version
    const corrections: unknown[] = []
    const abandons: unknown[] = []
    let ordinaryCancelled = false
    let stale = activity
    const decisions: string[] = []
    const transitions: {url:string; version:number}[] = []
    const viewedRuns: string[] = []
    vi.stubGlobal('WebSocket', class {
      onmessage: ((event: {data:string}) => void) | null = null
      constructor(url: string) {
        if (url.includes('/sessions/')) queueMicrotask(() => this.onmessage?.({data:JSON.stringify({
          type:'hello', workspace_id:'ws_1', session_id:selected.session_id, stream_epoch:'test', sequence:0,
        })}))
      }
      send() {}
      close() {}
    })
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async (input, init) => {
      const url = String(input)
      const pending = settled ? [unknown] : [approval, unknown]
      if (url === '/v1/snapshot') {
        return Response.json({cursor: isolatedApproval.snapshot.cursor,
          workflow_runs: includeRun ? [run] : [], pending_approvals: pending})
      }
      if (url === '/v1/sessions?limit=100') return Response.json({sessions:[session, unrelated]})
      if (url.endsWith('/capabilities')) return Response.json({...capabilities,
        activity_stream: activity ? {schema:1} : undefined,
        features:{chat:{available:true}, workflow_chat_routing:{available:activity}},
      })
      if (url.endsWith('/providers')) return providerResponse()
      if (url.endsWith('/computer-use/settings')) return new Response(null, {status:404})
      if (url.endsWith('/settings')) {
        const view = await settingsResponse().json()
        return Response.json({...view, sources:{model:{scope:'session'}}})
      }
      if (url.endsWith('/' + selected.session_id)) return Response.json({session:selected})
      if (url.includes('/snapshot')) return Response.json({
        session:selected, stream_epoch:'test', sequence:0, event_cursor:0,
        timeline:{items:settled ? [resultItem] : [], next_cursor:null, has_more:false, bytes:0},
        queue:{items:[], revision:1, paused:false, active_agent_run_id:null},
        stages:[], execution:settled ? activity ? isolatedApproval.idle_execution : {
          ...isolatedApproval.idle_execution, state:'running', owner:'chat',
        } : isolatedApproval.execution, draft:null,
        acceptance_tasks: settled ? [
          ...(taskStatus === 'ready_for_acceptance' ? [{...target, task:{...target.task, row_version:rootVersion}}] : []),
          ...(activity && !ordinaryCancelled ? [{task:ordinary, summary:'普通任务', workflow_run_id:null}] : []),
        ] : [],
        returned_workflow_tasks: taskStatus === 'open'
          ? [{...target, task:{...target.task, status:taskStatus, row_version:rootVersion}}] : [],
        activities: activity ? isolatedApproval.activities : [],
        activity_epoch:'test', activity_sequence:0,
      })
      if (url.endsWith('/activities')) return Response.json({items:[], truncated:false})
      if (url.includes('/workflow-operations')) return Response.json({operations:[]})
      if (url.endsWith('/workflow-interactions')) return Response.json({items:[], next_cursor:null})
      if (url.includes('/approvals?')) return Response.json({approvals:pending})
      if (url.endsWith('/task-actions/' + ordinary.task_run_id)) {
        abandons.push(JSON.parse(String(init?.body)))
        return Response.json({error:{message:'任务已变化',code:'stale'}},{status:409})
      }
      if (url.endsWith('/workflow-runs/' + run.workflow_run_id + '/rerun')) {
        corrections.push(JSON.parse(String(init?.body)))
        return Response.json({result:{}})
      }
      if (url.includes('/workflow-runs/')) {
        viewedRuns.push(url)
        return new Response(null, {status:404})
      }
      if (url.endsWith('/resolve')) {
        decisions.push(url)
        settled = true
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>
        expect('approved' in body).toBe(false)
        return Response.json({result:{approval:{...approval,
          resolution: body.decision !== 'deny' ? 'approved' : 'denied',
          resolved_at:approval.created_at, row_version:2}, delivery:'live', executed:false}})
      }
      const rootTaskUrl = `/v1/tasks/${target.task.task_run_id}`
      const ordinaryTaskUrl = `/v1/tasks/${ordinary.task_run_id}`
      if (url === rootTaskUrl) return Response.json({task:{...target.task, status:taskStatus, row_version:rootVersion}})
      if (url === ordinaryTaskUrl) return Response.json({task:ordinaryCancelled
        ? {...ordinary, status:'cancelled', row_version:ordinary.row_version + 1} : ordinary})
      if (url === ordinaryTaskUrl + '/cancel' || url === rootTaskUrl + '/accept' ||
        url === rootTaskUrl + '/resume' || url === rootTaskUrl + '/cancel') {
        transitions.push({url, version:JSON.parse(String(init?.body)).expected_row_version})
        if (url === ordinaryTaskUrl + '/cancel') {
          ordinaryCancelled = true
          return Response.json({result:{}})
        }
        rootVersion += 1
        if (stale) {
          stale = false
          return Response.json({error:{code:'stale', message:'任务版本已变化'}}, {status:409})
        }
        taskStatus = url.endsWith('/accept') ? 'accepted' : url.endsWith('/resume') ? 'open' : 'cancelled'
        return Response.json({result:{task:{...target.task, status:taskStatus, row_version:rootVersion}}})
      }
      return new Response(null, {status:404})
    }})
    const store = new SyncStore({client, token:''})
    const render = (key = 'initial') => act(async () => root.render(<ChatWorkspace key={key} client={client} store={store}
      workspaceId="ws_1" cursor={0} selected={selected.session_id} onSelectSession={() => {}}
      onCreateSession={async () => {}} onSessionUpserted={() => {}} onSettings={() => {}}
      onWorkflowEdit={() => {}} onNavigate={() => {}} />))
    try {
      await act(async () => store.start())
      await render()
      expect(screen.queryAllByRole('button', {name:'允许本次执行'})).toHaveLength(0)
      selected = session
      includeRun = false
      await act(async () => {store.stop(); await store.start()})
      await render()
      expect(await screen.findAllByRole('button', {name:'允许本次执行'})).toHaveLength(1)
      includeRun = true
      await act(async () => {store.stop(); await store.start()})
      const allow = await screen.findByRole('button', {name:'允许本次执行'})
      expect(allow.closest('.exec-region') !== null).toBe(activity)
      const user = userEvent.setup()
      await user.click(screen.getByRole('button', {name:'显示执行面板'}))
      await user.click(screen.getByRole('button', {name:'计划与工作流'}))
      await waitFor(() => expect(viewedRuns).toContain(`/v1/workflow-runs/${run.workflow_run_id}`))
      await user.click(activity ? allow : screen.getByRole('button', {name:'拒绝'}))
      await waitFor(() => expect(decisions).toEqual([`/v1/approvals/${approval.approval_id}/resolve`]))
      await waitFor(() => expect(screen.queryByRole('button', {name:'允许本次执行'})).toBeNull())
      await act(async () => {store.stop(); await store.start()})
      expect(screen.queryByRole('button', {name:'允许本次执行'})).toBeNull()

      const input = screen.getByLabelText('消息输入')
      const sendCommand = async (command: string) => {
        await user.type(input, command)
        await user.click(screen.getByRole('button', {name:'发送'}))
      }
      if (activity) {
        const selector = await screen.findByLabelText<HTMLSelectElement>('待验收任务')
        expect(selector.value).toBe('')
        expect(screen.queryByRole('button', {name:'接受结果'})).toBeNull()
        await user.click(screen.getByRole('button', {name:`任务 ${target.task.task_run_id.slice(-8)}`}))
        expect(selector.value).toBe(target.task.task_run_id)
        const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
        try {
          await sendCommand('/task abandon')
          expect(abandons).toHaveLength(0)
          await sendCommand('/task abandon')
          await waitFor(() => expect(abandons).toEqual([expect.objectContaining({
            action: 'abandon', confirmed: true, expected_row_version: ordinary.row_version,
          })]))
        } finally { confirm.mockRestore() }
        await sendCommand('/task cancel')
        await waitFor(() => expect(ordinaryCancelled).toBe(true))
        await sendCommand('/accept')
        await screen.findByText('任务版本已变化')
        await user.click(screen.getByRole('button', {name:'接受结果'}))
        await screen.findByText('任务结果已接受。', {exact:false})
        expect(transitions).toEqual([
          {url:`/v1/tasks/${ordinary.task_run_id}/cancel`, version:ordinary.row_version},
          {url:`/v1/tasks/${target.task.task_run_id}/accept`, version:target.task.row_version},
          {url:`/v1/tasks/${target.task.task_run_id}/accept`, version:target.task.row_version + 1},
        ])
      } else {
        await user.click(await screen.findByRole('button', {name:'退回修正'}))
        await user.click(await screen.findByRole('button', {name:'编写修正说明'}))
        await user.type(screen.getByLabelText('修正要求'), '补充报告')
        expect((input as HTMLTextAreaElement).value).toBe('')
        await user.click(screen.getByRole('button',{name:'确认修正并完整重跑'}))
        await waitFor(() => expect(corrections).toEqual([expect.objectContaining({
          full:true, correction:{origin_session_id:session.session_id, task_run_id:target.task.task_run_id,
            expected_row_version:rootVersion, instructions:'补充报告'},
        })]))
        await render('reload')
        await user.click(await screen.findByRole('button', {name:'取消原任务'}))
        await waitFor(() => expect(screen.queryByRole('button', {name:'取消原任务'})).toBeNull())
        expect(transitions).toEqual([
          {url:`/v1/tasks/${target.task.task_run_id}/resume`, version:target.task.row_version},
          {url:`/v1/tasks/${target.task.task_run_id}/cancel`, version:target.task.row_version + 1},
        ])
      }
      expect(screen.queryByRole('button', {name:'接受结果'})).toBeNull()
    } finally {
      store.stop()
      vi.unstubAllGlobals()
    }
  })

  it.each([true, false])('refreshes old workflow cards for the current session, C route = %s', async routing => {
    let socket: SessionSocket | undefined
    class SessionSocket {
      onmessage: ((event: {data:string}) => void) | null = null
      constructor() { socket = this }
      send() {}
      close() {}
    }
    vi.stubGlobal('WebSocket', SessionSocket)
    const requests: string[] = []
    const reads = {capabilities: 0, session: 0, task: 0}
    const projectedTask = {...isolatedApproval.current_task, session_id:created.session_id,
      status:'open', row_version:1}
    const projectedSession = {...created, current_task_run_id:projectedTask.task_run_id}
    let taskVersion = 1
    let label = '新工作流'
    const card = (position: number, text: string) => ({
      client_message_id: 'card' + position, position, text, status:'settled', run_status:'completed',
      task_run_id:projectedTask.task_run_id,
      workflow:{workflow_definition_id:'test', workflow_revision_id:'one'},
    })
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async input => {
      const url = String(input)
      if (url.endsWith('/capabilities')) {
        reads.capabilities++
        return Response.json({
          ...capabilities, features:{chat:{available:true}, workflow_chat_routing:{available:routing}},
        })
      }
      if (url.endsWith('/settings') && !url.includes('/computer-use/')) {
        const view = await settingsResponse().json()
        return Response.json({...view, sources:{model:{scope:'session'}, permission:{scope:'session'}}})
      }
      if (url.endsWith('/providers')) return providerResponse()
      if (url.endsWith('/' + created.session_id)) {
        reads.session++
        return Response.json({session:projectedSession})
      }
      if (url.endsWith('/tasks/' + projectedTask.task_run_id)) {
        reads.task++
        return Response.json({task:{...projectedTask, row_version:taskVersion}})
      }
      if (url.endsWith('/snapshot')) return Response.json({
        session:projectedSession, current_task_row_version:taskVersion,
        stream_epoch:'test', sequence:0, event_cursor:0, draft:null,
        timeline:{items:[], next_cursor:null}, queue:{items:[], revision:1, paused:false},
      })
      if (url.includes('/workflow-interactions')) {
        requests.push(url)
        return Response.json(url.endsWith('?before=2')
          ? {items:[card(1, '旧工作流')], next_cursor:null}
          : {items:[card(2, label)], next_cursor:'2'})
      }
      return new Response(null, {status:404})
    }})
    const store = new SyncStore({client, token:''})
    const render = (cursor: number) => root.render(<ChatWorkspace client={client} store={store} workspaceId="ws_1"
      cursor={cursor} selected={created.session_id} onSelectSession={() => {}} onCreateSession={async () => {}}
      onSessionUpserted={() => {}} onSettings={() => {}} onWorkflowEdit={() => {}} onNavigate={() => {}} />)
    const send = (type: string, sequence: number, session = created.session_id) =>
      socket?.onmessage?.({data:JSON.stringify({
        type, sequence, workspace_id:'ws_1', session_id:session, stream_epoch:'test',
        message_id:'live', payload:{node_run_id:'node', text:'增量'},
      })})
    try {
      await act(async () => render(0))
      await screen.findByText('新工作流')
      expect(requests).toHaveLength(1)
      await waitFor(() => expect(reads).toEqual({capabilities:1, session:0, task:1}))
      await userEvent.click(screen.getByRole('button', {name:'更早的工作流任务'}))
      await screen.findByText('旧工作流')
      await act(async () => {
        ;(store as unknown as {patch(state: {cursor: number}): void}).patch({cursor:1})
        render(1)
        send('queue_changed', 1, 'another-session')
        send('reply_delta', 1)
        send('stage', 2)
      })
      expect(requests).toHaveLength(2)
      expect(reads).toEqual({capabilities:1, session:0, task:1})
      taskVersion++
      label = '更新后的工作流'
      await act(async () => send('queue_changed', 3))
      await screen.findByText(label)
      await waitFor(() => expect(reads).toEqual({capabilities:1, session:0, task:2}))
      expect(screen.getByText('旧工作流')).toBeDefined()
      expect(screen.queryByRole('button', {name:'更早的工作流任务'})).toBeNull()
      const cardArticle = screen.getByText('更新后的工作流').closest('article')!
      await userEvent.click(within(cardArticle).getByRole('button', {name:'追问此结果'}))
      const followUp = '请基于这份工作流结果继续：'
      expect(screen.getByLabelText('消息输入')).toHaveProperty('value', followUp)
      expect(new DraftStorage(sessionStorage).read('ws_1', created.session_id)).toBe(followUp)
    } finally { vi.unstubAllGlobals() }
  })

  it('persists the latest text and workflow together after a failed save', async () => {
    const drafts = new DraftStorage(sessionStorage)
    const sid = created.session_id
    const choice = {label:'已绑定流程', reference:{workflow_definition_id:'wf', workflow_revision_id:'r1'}}
    drafts.write('ws_1', sid, '旧文本', undefined, choice)
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl:async input => {
      const url = String(input)
      if (url.endsWith('/capabilities')) return Response.json({
        ...capabilities, features:{chat:{available:true}, workflow_chat_routing:{available:true}},
      })
      if (url.endsWith('/snapshot')) return Response.json({
        session:created, stream_epoch:'test', sequence:0,
        timeline:{items:[], next_cursor:null}, queue:{items:[], revision:1, paused:false, active_agent_run_id:null},
      })
      return new Response(null, {status:404})
    }})
    vi.stubGlobal('WebSocket', class { close() {} })
    const store = new SyncStore({client, token:''})
    const save = vi.spyOn(DraftStorage.prototype, 'write')
    const select = (selected: string) => act(async () => root.render(<ChatWorkspace client={client} store={store}
      workspaceId="ws_1" cursor={0} selected={selected} onSelectSession={() => {}}
      onCreateSession={async () => {}} onSessionUpserted={() => {}} onSettings={() => {}}
      onWorkflowEdit={() => {}} onNavigate={() => {}}/>))
    try {
      await select(sid)
      const input = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
      const clear = screen.getByRole('button', {name:'取消指定工作流，恢复普通对话'})
      act(() => {
        fireEvent.change(input, {target:{value:'同周期文本'}})
        fireEvent.click(clear)
      })
      expect(drafts.readDraft('ws_1', sid)).toEqual({text:'同周期文本'})

      await select('ses_other')
      drafts.write('ws_1', sid, '保存前文本', undefined, choice)
      await select(sid)
      save.mockImplementationOnce(() => { throw new Error('浏览器无法保存草稿') })
      fireEvent.click(screen.getByRole('button', {name:'取消指定工作流，恢复普通对话'}))
      expect(screen.getByText(/浏览器无法保存草稿/)).toBeDefined()
      const blocked = new Event('morrow:before-workspace-switch', {cancelable:true})
      act(() => { window.dispatchEvent(blocked) })
      expect(blocked.defaultPrevented).toBe(true)

      fireEvent.change(screen.getByLabelText('消息输入'), {target:{value:'重试后文本'}})
      expect(drafts.readDraft('ws_1', sid)).toEqual({text:'重试后文本'})
      expect(screen.queryByText(/浏览器无法保存草稿/)).toBeNull()
      await select('ses_other')
      fireEvent.change(screen.getByLabelText('消息输入'), {target:{value:'另一个草稿'}})
      await select(sid)
      expect(screen.getByLabelText('消息输入')).toHaveProperty('value','重试后文本')
      expect(screen.queryByRole('button', {name:'取消指定工作流，恢复普通对话'})).toBeNull()
      expect(drafts.read('ws_1', 'ses_other')).toBe('另一个草稿')
    } finally {
      save.mockRestore()
      vi.unstubAllGlobals()
    }
  })

  it.each([
    'accepted', 'rejected', 'discarded', 'unknown', 'wrong id', 'edited text', 'edited workflow',
    'reopened rejection', 'reopened edit', 'settled during mount', 'settled before listener',
  ] as const)(
    'settles a send across a session switch without losing drafts (%s)', async mode => {
    const drafts = new DraftStorage(sessionStorage)
    const sent: InteractionInput[] = []
    let discarded = false
    let settle: ((value: Response) => void) | undefined
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl:async (input, init) => {
      const url = String(input)
      if (url.endsWith('/capabilities')) return Response.json({...capabilities, features:{chat:{available:true}}})
      if (url.endsWith('/settings') && !url.includes('/computer-use/')) {
        const view = await settingsResponse().json()
        return Response.json({...view, sources:{model:{scope:'session'}, permission:{scope:'session'}}})
      }
      if (url.endsWith('/providers')) return providerResponse()
      if (url.endsWith('/snapshot')) return Response.json({
        session:{...created, session_id:url.split('/').at(-2)}, stream_epoch:'test', sequence:0,
        timeline:{items:[], next_cursor:null},
        queue:{items:[], revision:1, active_agent_run_id:null, paused:false},
      })
      if (url.endsWith('/discard')) {
        discarded = true
        return Response.json({receipt:null})
      }
      if (url.endsWith('/interactions') && init?.method === 'POST') {
        sent.push(JSON.parse(String(init.body)))
        return new Promise(resolve => { settle = resolve })
      }
      return new Response(null, {status:404})
    }})
    vi.stubGlobal('WebSocket', class {
      onmessage?: (event: {data:string}) => void
      constructor(url: string) {
        const sid = new URL(url, 'http://localhost').pathname.split('/').at(-2)
        queueMicrotask(() => this.onmessage?.({data:JSON.stringify({type:'hello',
          workspace_id:'ws_1', session_id:sid, stream_epoch:'test', sequence:0})}))
      }
      close() {}
    })
    const store = new SyncStore({client, token:''})
    // A sibling can observe the new mount before passive effects subscribe.
    function SettleOnMount() {
      useLayoutEffect(() => {
        const input = sent.at(-1)!
        new OutboxStorage(sessionStorage).write('ws_1', created.session_id, null)
        window.dispatchEvent(new CustomEvent('morrow:send-settled', {detail:{
          key:drafts.key('ws_1', created.session_id), input, accepted:false, cleared:false, error:'未接纳',
        }}))
      }, [])
      return null
    }
    const select = (selected: string) => act(async () => {
      const reopening = selected === created.session_id && sent.length > 0
      root.render(<>
        {reopening && mode === 'settled before listener' && <SettleOnMount/>}
        <ChatWorkspace client={client} store={store}
          workspaceId="ws_1" cursor={0} selected={selected} onSelectSession={() => {}}
          onCreateSession={async () => {}} onSessionUpserted={() => {}} onSettings={() => {}}
          onWorkflowEdit={() => {}} onNavigate={() => {}}/>
        {reopening && mode === 'settled during mount' && <SettleOnMount/>}
      </>)
    })
    const receipt = (status: string, id = sent.at(-1)!.client_message_id) =>
      Response.json({receipt:{status, client_message_id:id}})
    const accepted = () => act(async () => settle!(receipt('queued')))
    try {
      await select(created.session_id)
      const input = screen.getByLabelText('消息输入')
      fireEvent.change(input, {target:{value:'发送文本'}})
      const send = await screen.findByRole('button', {name:'发送'})
      await waitFor(() => expect(send).toHaveProperty('disabled',false))
      fireEvent.compositionStart(input)
      fireEvent.keyDown(input, {key:'Enter', isComposing:true})
      expect(sent).toHaveLength(0)
      fireEvent.compositionEnd(input)
      if (mode === 'accepted') {
        await act(async () => { send.click(); send.click() })
      } else {
        fireEvent.keyDown(input, {key:'Enter'})
        fireEvent.keyDown(input, {key:'Enter'})
      }
      expect(sent.map(item => item.text)).toEqual(['发送文本'])
      fireEvent.change(input, {target:{value:'继续编辑'}})
      await accepted()
      expect(input).toHaveProperty('value','继续编辑')
      expect(drafts.read('ws_1', created.session_id)).toBe('继续编辑')
      fireEvent.keyDown(input, {key:'Enter'})
      expect(sent.map(item => item.text)).toEqual(['发送文本','继续编辑'])
      await select('ses_other')
      fireEvent.change(screen.getByLabelText('消息输入'), {target:{value:'另一个会话'}})
      const workflow = {label:'新工作流', reference:{workflow_definition_id:'test', workflow_revision_id:'wrev_b'}}
      if (mode === 'edited text') drafts.write('ws_1', created.session_id, '切换后新版本')
      if (mode === 'edited workflow') drafts.write('ws_1', created.session_id, '继续编辑', undefined, workflow)
      if (mode === 'settled during mount' || mode === 'settled before listener') {
        await select(created.session_id)
        await accepted() // A late callback for the cleared ID must be ignored.
        expect(screen.queryByRole('button', {name:'核对并重试原消息'})).toBeNull()
        if (mode === 'settled during mount') expect(screen.getByText('未接纳')).toBeDefined()
        expect(screen.getByLabelText('消息输入')).toHaveProperty('value','继续编辑')
        return
      }
      const reopened = mode === 'reopened rejection' || mode === 'reopened edit'
      if (reopened) {
        await select(created.session_id)
        if (mode === 'reopened edit') fireEvent.change(screen.getByLabelText('消息输入'), {target:{value:'切回后新版本'}})
      }
      await act(async () => settle!(
        mode === 'rejected' || mode === 'reopened rejection'
          ? Response.json({error:{code:'unavailable', message:'未接纳', admission:'rejected'}}, {status:503})
          : mode === 'unknown' ? Response.json({receipt:{}})
          : receipt(mode === 'discarded' ? 'discarded' : 'queued', mode === 'wrong id' ? 'wrong' : undefined),
      ))
      if (reopened) {
        expect(screen.getByLabelText('消息输入')).toHaveProperty('value', mode === 'reopened edit' ? '切回后新版本' : '继续编辑')
        await waitFor(() => expect(screen.getByRole('button', {name:'发送'})).toHaveProperty('disabled',false))
        return
      }
      expect(discarded).toBe(mode === 'rejected')
      expect(drafts.read('ws_1', created.session_id)).toBe(
        mode === 'accepted' ? '' : mode === 'edited text' ? '切换后新版本' : '继续编辑',
      )
      expect(drafts.readDraft('ws_1', created.session_id).workflow).toEqual(mode === 'edited workflow' ? workflow : undefined)
      expect(drafts.read('ws_1', 'ses_other')).toBe('另一个会话')
      expect(screen.getByLabelText('消息输入')).toHaveProperty('value','另一个会话')
    } finally { vi.unstubAllGlobals() }
  })

  it.each([
    { mode: 'ordinary chat', ordinaryRouting: true, concurrent: false },
    { mode: 'default tools', ordinaryRouting: false, concurrent: true },
  ])('routes direct-run input and pause in $mode', async ({ordinaryRouting, concurrent}) => {
    const run = {kind:'run', id:'wrun_visible', status:'running', version:7} satisfies ControlTargetWire
    const background = concurrentSnapshot.execution.executions.find(item => item.owner === 'workflow')!
    const draft = {kind:'draft', id:'wdraft_visible', status:'valid', version:1} satisfies ControlTargetWire
    const features = concurrent ? concurrentSnapshot.features : { workflow_chat_routing:{available:ordinaryRouting} }
    let stale = concurrent
    let releaseControl: (() => void) | undefined
    let releaseInterpretation: (() => void) | undefined
    const mutations: Array<{url:string; body:Record<string, unknown>}> = []
    class ChatSocket {
      onmessage: ((event: {data:string}) => void) | null = null
      constructor() {
        queueMicrotask(() => this.onmessage?.({data: JSON.stringify({
          type:'hello', workspace_id:'ws_1', session_id:created.session_id,
          stream_epoch:'test', sequence:0,
        })}))
      }
      send() {}
      close() {}
    }
    vi.stubGlobal('WebSocket', ChatSocket)
    try {
      const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async (input, options) => {
        const url = String(input)
        const method = options?.method ?? 'GET'
        if (url.endsWith('/capabilities')) return Response.json({
          ...capabilities, features:{chat:{available:true}, ...features},
        })
        if (url.endsWith('/settings') && !url.endsWith('/computer-use/settings')) {
          const settings = {model:{provider_id:'demo', model_id:'demo'}, generation:null, permission:'manual'}
          const document = {settings, revision:1}
          return Response.json({
            effective:settings, documents:{session:document, workspace:document, global:document},
            sources:{model:{scope:'session'}, generation:{scope:'session'}, permission:{scope:'session'}},
            permission_presets:[{preset:'manual', label:'普通写入与命令直接执行', available:true}],
          })
        }
        if (url.includes('/catalog/workflow-definitions')) return Response.json({
          workflow_definitions:[{workflow_definition_id:'pipeline', source:{name:'迁移核对'},
            head:{enabled:true, workflow_revision_id:'wrev_selected'}}],
        })
        if (url.endsWith('/providers')) return Response.json({
          providers:[{provider_id:'demo', credential_status:'unchecked', models:[{model_id:'demo'}]}],
        })
        if (url.endsWith('/' + created.session_id)) return Response.json({session:created})
        if (url.endsWith('/workflow-interactions')) return Response.json({items:[], next_cursor:null})
        if (url.endsWith('/snapshot')) return Response.json({
          session:created, stream_epoch:'test', sequence:0, event_cursor:0, draft:null,
          timeline:{items:[], next_cursor:null, has_more:false, bytes:0},
          queue:{items:[], revision:1, paused:false,
            active_agent_run_id:concurrent ? concurrentSnapshot.execution.agent_run_id : null},
          execution:concurrent ? {
            ...concurrentSnapshot.execution,
            executions:concurrentSnapshot.execution.executions.map(item => item.owner === 'workflow'
              ? {...item, row_version:background.row_version! + Number(!stale)} : item),
          } : {owner:'workflow', state:'running', workflow_run_id:run.id, row_version:7,
            control_channel:ordinaryRouting ? 'workflow_operation' : 'workflow_run',
            allowed_actions:['pause'], accepts_chat_input:true, node_run_ids:[], executions:[], revision:2},
        })
        if (url.endsWith('/task-plan?view=workbench')) return Response.json({
          binding:null, draft:null, operations:[], run:{workflow_run_id:run.id, status:'running', nodes:[]},
          control:{state:'running'}, control_targets:concurrent ? [draft] : [run], candidate:null,
        })
        if (method !== 'POST') return new Response(null, {status:404})
        const body = JSON.parse(String(options?.body)) as Record<string,unknown>
        mutations.push({url, body})
        if (url.endsWith('/workflow-operations')) {
          if (stale) {
            stale = false
            return Response.json({error:{code:'stale', message:'运行版本已更新'}}, {status:409})
          }
          if (concurrent) await new Promise<void>(resolve => {releaseControl = resolve})
          return Response.json({result:{}})
        }
        return Response.json({receipt:{status:'queued', client_message_id:body.client_message_id}})
      }})
      const store = new SyncStore({client, token:''})
      await act(async () => root.render(<ChatWorkspace client={client} store={store} workspaceId="ws_1"
        cursor={0} selected={created.session_id} onSelectSession={() => {}} onCreateSession={async () => {}}
        onSessionUpserted={() => {}} onSettings={() => {}} onWorkflowEdit={() => {}} onNavigate={() => {}} />))
      const user = userEvent.setup()
      if (concurrent) {
        expect(screen.queryByLabelText('发送目标')).toBeNull()
        expect(screen.queryByLabelText('控制对象')).toBeNull()
        const input = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
        await user.type(input, '补充问题')
        await user.click(screen.getByRole('button', {name:'提交补充'}))
        await waitFor(() => expect(mutations[0]).toMatchObject({
          url:expect.stringMatching(/interactions$/), body:{text:'补充问题', intent:'follow_up'},
        }))
        const row = screen.getByText(new RegExp(background.workflow_run_id!.slice(-8))).parentElement!
        const stop = within(row).getByRole('button', {name:'停止'})
        await user.click(stop)
        await screen.findByText('运行版本已更新')
        const expectedBody = {action:'cancel', workflow_run_id:background.workflow_run_id,
          command_id:expect.stringMatching(/^cmd_cancel_/)}
        expect(mutations[1]?.body).toMatchObject({...expectedBody, expected_row_version:background.row_version})
        await user.dblClick(stop)
        expect(mutations.filter(item => item.url.endsWith('/workflow-operations'))).toHaveLength(2)
        expect(mutations[2]?.body).toMatchObject({...expectedBody, expected_row_version:background.row_version! + 1})
        expect(mutations[2]?.body.command_id).not.toBe(mutations[1]?.body.command_id)
        await act(async () => releaseControl?.())
        return
      }
      if (ordinaryRouting) {
        const input = await screen.findByLabelText<HTMLTextAreaElement>('消息输入')
        expect(screen.queryByLabelText('发送目标')).toBeNull()
        await user.click(screen.getByRole('button', {name:'添加内容'}))
        await user.click(screen.getByRole('menuitem', {name:/使用已发布工作流/}))
        await user.click(await screen.findByRole('button', {name:/迁移核对/}))
        await user.type(input, '先暂停运行，等我核对')
        await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button',{name:'发送'}).disabled).toBe(false))
        await user.click(screen.getByRole('button', {name:'发送'}))
        await waitFor(() => expect(mutations).toHaveLength(1))
        expect(mutations[0]).toMatchObject({
          url:expect.stringMatching(/interactions$/),
          body:{intent:'send', text:'先暂停运行，等我核对',
            workflow_reference:{workflow_definition_id:'pipeline', workflow_revision_id:'wrev_selected'}},
        })
        await waitFor(() => expect(input.value).toBe(''))
        expect(screen.queryByRole('button', {name:'迁移核对'})).toBeNull()
        await user.click(screen.getByRole('button', {name:'暂停工作流'}))
        await waitFor(() => expect(mutations).toHaveLength(2))
        expect(mutations[1]).toMatchObject({
          url:expect.stringMatching(/workflow-operations$/),
          body:{action:'pause', expected_row_version:7, workflow_run_id:run.id},
        })
        return
      }
    } finally {
      releaseInterpretation?.()
      releaseControl?.()
      vi.unstubAllGlobals()
    }
  })

  it.each([true, false])('gates first-turn workflow selection, C route = %s', async routing => {
    const reference = {workflow_definition_id:'pipeline', workflow_revision_id:'wrev_exact'}
    const draftStore = new DraftStorage(sessionStorage)
    const sent: InteractionInput[] = []
    const saved: unknown[] = []
    const persist = vi.fn(async () => created)
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async (input, init) => {
      const url = String(input)
      if (url.endsWith('/chat-settings')) {
        const view = await settingsResponse().json()
        return Response.json({...view, permission_presets: [...view.permission_presets,
          {preset:'auto-safe', label:'安全操作自动', available:true},
        ]})
      }
      if (url.endsWith('/settings')) {
        if (init?.method === 'POST') saved.push(JSON.parse(String(init.body)))
        return settingsResponse()
      }
      if (url.endsWith('/providers')) return providerResponse()
      if (url.includes('/catalog/workflow-definitions')) return Response.json({
        workflow_definitions:[{workflow_definition_id:'pipeline', source:{name:'缓存审查'},
          head:{enabled:true, workflow_revision_id:'wrev_exact'}}],
      })
      sent.push(JSON.parse(String(init?.body)))
      return Response.json({receipt:{status:'queued', client_message_id:sent.at(-1)!.client_message_id}}, {status:202})
    }})
    const caps = {...workflowCapabilities, features:{workflow_chat_routing:{available:routing}}}
    const render = async (id: string) => act(async () => root.render(<DraftSession key={id}
      client={client} workspace="ws_1" draftId={id} capabilities={caps} drafts={draftStore}
      onPersistSession={persist} onSelectSession={() => {}} onSessionUpserted={() => {}} />))
    const user = userEvent.setup()
    await render('draft_reference')
    await user.click(screen.getByRole('button',{name:'添加内容'}))
    if (!routing) {
      expect(screen.queryByRole('menuitem', {name:'使用已发布工作流'})).toBeNull()
      return
    }
    await user.click(screen.getByRole('menuitem',{name:'使用已发布工作流'}))
    await user.click(await screen.findByText('缓存审查'))
    expect(persist).not.toHaveBeenCalled()
    await user.click(screen.getByLabelText(/^首轮权限：/))
    await user.click(screen.getByRole('button', {name: /本机执行 · 自动批准安全项/}))
    await user.type(screen.getByLabelText('消息输入'), '检查缓存')
    await render('draft_other')
    expect(screen.queryByRole('button',{name:'缓存审查'})).toBeNull()
    await render('draft_reference')
    const tag = screen.getByRole('button',{name:'缓存审查'})
    await user.click(tag)
    expect(screen.getAllByRole('button',{name:'缓存审查'})).toHaveLength(1)
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('button',{name:'发送'}))
    await waitFor(() => expect(sent).toHaveLength(1))
    expect(sent[0]).toMatchObject({
      text:'检查缓存', intent:'send', workflow_reference:reference, settings:{permission:'auto-safe'},
    })
    expect(saved).toEqual([])
    expect(draftStore.readDraft('ws_1',created.session_id).workflow).toBeUndefined()
  })

  it('does not create a Core Session until the first Prompt is sent', async () => {
    const calls: Array<{url: string; method: string}> = []
    const fetchImpl: typeof fetch = vi.fn(async (input, init) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      calls.push({url, method})
      if (url.endsWith('/chat-settings')) return settingsResponse()
      if (url.endsWith('/providers')) return providerResponse()
      if (method === 'GET' && url.includes('/interactions/')) {
        return new Response(JSON.stringify({error: {code: 'not_found', message: 'missing'}}), {status: 404})
      }
      if (method === 'POST' && url.endsWith('/sessions')) {
        return new Response(JSON.stringify({result: {session: created}}), {status: 200})
      }
      if (method === 'POST' && url.endsWith('/interactions')) {
        return new Response(JSON.stringify({receipt: {client_message_id: JSON.parse(String(init?.body)).client_message_id, interaction_id: 'int', status: 'queued', revision: 1, queue_position: 1, agent_run_id: null, turn_id: null}}), {status: 200})
      }
      return new Response(JSON.stringify({}), {status: 200})
    })
    const client = new ApiClient({baseUrl: '', token: '', fetchImpl})
    const memory = storage()
    const onSelectSession = vi.fn()
    await act(async () => {
      root.render(<DraftSession
        client={client}
        workspace="ws_1"
        draftId="draft_test"
        capabilities={capabilities}
        drafts={new DraftStorage(memory)}
        onPersistSession={() => client.createChatSession('ws_1', commandId('chat_session'))}
        onSelectSession={onSelectSession}
        onSessionUpserted={() => {}}
      />)
    })

    expect(calls.some(call => call.method === 'POST' && call.url.endsWith('/sessions'))).toBe(false)
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('消息输入'), '第一条 Prompt')
    await user.click(screen.getByRole('button', {name: '发送'}))

    await waitFor(() => expect(onSelectSession).toHaveBeenCalledWith(created.session_id))
    const postUrls = calls.filter(call => call.method === 'POST').map(call => call.url)
    expect(postUrls.findIndex(url => url.endsWith('/sessions'))).toBeGreaterThanOrEqual(0)
    expect(postUrls.findIndex(url => url.endsWith('/interactions'))).toBeGreaterThan(
      postUrls.findIndex(url => url.endsWith('/sessions')),
    )
  })

  it.each(['rejected', 'rejected_with_receipt', 'retry_rejected', 'lost', 'in_flight', 'discarded', 'discard_winner'] as const)('keeps retry identity according to admission: %s', async mode => {
    const sent: InteractionInput[] = []
    const client = new ApiClient({baseUrl: '', token:'', fetchImpl: async (input, init) => {
      const url = String(input)
      if (url.endsWith('/chat-settings')) return settingsResponse()
      if (url.endsWith('/providers')) return providerResponse()
      if (url.endsWith('/discard')) return Response.json({receipt:(mode === 'rejected_with_receipt' || mode === 'discard_winner')
        ? {status:'queued', client_message_id:sent[0].client_message_id} : null})
      if (init?.method === 'POST') {
        sent.push(JSON.parse(String(init.body)))
        if (((mode === 'rejected' || mode === 'rejected_with_receipt') && sent.length === 1) || (mode === 'retry_rejected' && sent.length === 2)) {
          return Response.json({error:{code:'unavailable',message:'未接纳',admission:'rejected'}}, {status:503})
        }
        if (sent.length > 1) return Response.json({receipt:{status:'queued', client_message_id:sent.at(-1)!.client_message_id}}, {status:202})
        throw new TypeError('reply lost')
      }
      if (mode === 'lost') return Response.json({receipt:{status:'consumed', client_message_id:sent[0].client_message_id}})
      return Response.json({error:{code:'not_found',message:'missing'}}, {status:404})
    }})
    const drafts = new DraftStorage(sessionStorage)
    const selected = vi.fn()
    const persist = vi.fn(async () => created)
    await act(async () => root.render(<DraftSession client={client} workspace="ws_1" draftId="draft_retry"
      capabilities={capabilities} drafts={drafts} onPersistSession={persist} onSelectSession={selected} onSessionUpserted={() => {}} />))
    const user = userEvent.setup()
    const input = screen.getByLabelText('消息输入')
    await user.type(input,'版本 A')
    await user.click(screen.getByRole('button',{name:'发送'}))
    if (mode !== 'rejected_with_receipt') await screen.findByRole('alert')
    if (mode === 'discard_winner') await user.click(screen.getByRole('button',{name:'核对并放弃未接纳消息'}))
    if (mode === 'rejected_with_receipt' || mode === 'discard_winner') {
      await waitFor(() => expect(selected).toHaveBeenCalledWith(created.session_id))
      expect(drafts.read('ws_1', created.session_id)).toBe('')
      expect(sent).toHaveLength(1)
      return
    }
    await user.clear(input)
    await user.type(input,'版本 B')
    expect(drafts.read('ws_1',created.session_id)).toBe('版本 B')
    if (mode === 'rejected' || mode === 'retry_rejected' || mode === 'discarded') {
      if (mode === 'retry_rejected') await user.click(screen.getByRole('button',{name:'核对并重试原消息'}))
      if (mode === 'discarded') await user.click(screen.getByRole('button',{name:'核对并放弃未接纳消息'}))
      await waitFor(() => expect(screen.getByRole('button',{name:'发送'})).toHaveProperty('disabled',false))
      await user.click(screen.getByRole('button',{name:'发送'}))
      expect(sent.map(item => item.text)).toEqual(mode === 'retry_rejected' ? ['版本 A','版本 A','版本 B'] : ['版本 A','版本 B'])
      if (mode === 'retry_rejected') expect(sent[1]).toEqual(sent[0])
      expect(sent.at(-1)?.client_message_id).not.toBe(sent[0].client_message_id)
    } else {
      expect((screen.getByRole('button',{name:'发送'}) as HTMLButtonElement).disabled).toBe(true)
      await user.click(screen.getByRole('button',{name:'核对并重试原消息'}))
      expect(sent).toEqual(mode === 'lost' ? [sent[0]] : [sent[0],sent[0]])
      expect(drafts.read('ws_1', created.session_id)).toBe('版本 B')
    }
    expect(selected).toHaveBeenCalledWith(created.session_id)
    expect(persist).toHaveBeenCalledTimes(1)
  })

  it('moves the twentieth saved draft without a spare slot', async () => {
    const drafts = new DraftStorage(sessionStorage)
    for (let index = 0; index < MAX_DRAFTS; index += 1) drafts.write('ws_1', `draft_${index}`, `草稿 ${index}`)
    const persist = vi.fn(async () => created)
    const client = new ApiClient({baseUrl:'',token:'',fetchImpl: async (input, init) => {
      if (String(input).endsWith('/chat-settings')) return settingsResponse()
      if (String(input).endsWith('/providers')) return providerResponse()
      return Response.json({receipt:{status:'queued',client_message_id:JSON.parse(String(init?.body)).client_message_id}},{status:202})
    }})
    const render = async (id: string) => act(async () => root.render(<DraftSession key={id} client={client} workspace="ws_1" draftId={id}
      capabilities={capabilities} drafts={drafts} onPersistSession={persist} onSelectSession={() => {}} onSessionUpserted={() => {}} />))
    const user = userEvent.setup()
    await render('draft_19')
    expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '草稿 19')
    await user.click(screen.getByRole('button',{name:'发送'}))
    await waitFor(() => expect(persist).toHaveBeenCalledOnce())
    expect(drafts.read('ws_1','draft_19')).toBe('')
    expect(Object.keys(drafts.entries())).toHaveLength(19)
  })

  it.each(['full', 'editing', 'retyped', 'full_retyped'])('navigates from a first send through App (%s)', async mode => {
    const drafts = new DraftStorage(sessionStorage)
    const id = 'draft_app'
    vi.stubGlobal('requestAnimationFrame', vi.fn(() => 1))
    sessionStorage.setItem('morrow.selected.ws_1', id)
    if (mode.startsWith('full')) {
      for (let i = 0; i < MAX_DRAFTS; i++) drafts.write('ws_1', 'draft_' + i, '保留')
    } else {
      drafts.write('ws_1', id, '初稿', {model, generation:null, permission:'manual'})
    }
    const submissions: string[] = []
    let accept: (() => void) | undefined
    vi.stubGlobal('matchMedia', () => ({matches:false, addEventListener:vi.fn(), removeEventListener:vi.fn()}))
    vi.stubGlobal('WebSocket', class { close() {} })
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/v1/meta') return Response.json({workspace_id:'ws_1', instance_id:'core'})
      if (url === '/v1/workspaces') return Response.json({items:[{workspace_id:'ws_1', path:'/tmp/w', display_name:'W', available:true}], revision:1})
      if (url.endsWith('/capabilities')) return Response.json({...capabilities, features:{chat:{available:true}}})
      if (url.endsWith('/chat-settings')) return settingsResponse()
      if (url.endsWith('/settings') && !url.includes('/computer-use/')) {
        return Response.json({...await settingsResponse().json(), sources:{model:{scope:'session'},permission:{scope:'session'}}})
      }
      if (url.endsWith('/providers')) return providerResponse()
      if (url.endsWith('/sessions') && init?.method === 'POST') return Response.json({result:{session:created}})
      if (url.includes('/sessions?')) return Response.json({sessions:[], next_cursor:null})
      if (url.endsWith('/interactions') && init?.method === 'POST') {
        const {client_message_id} = JSON.parse(String(init.body))
        submissions.push(client_message_id)
        return new Promise<Response>(resolve => {
          accept = () => resolve(Response.json({receipt:{status:'queued', client_message_id}}))
        })
      }
      if (url.endsWith('/snapshot')) return Response.json({
        workflow_runs:[], pending_approvals:[], cursor:0, session:created, stream_epoch:'test', sequence:0,
        timeline:{items:[], next_cursor:null}, queue:{items:[], revision:1, paused:false},
      })
      return new Response(null, {status:404})
    })
    try {
      await act(async () => root.render(<App/>))
      const input = await screen.findByLabelText('消息输入')
      fireEvent.change(input, {target:{value:'第一条'}})
      const send = screen.getByRole('button', {name:'发送'})
      await waitFor(() => expect(send).toHaveProperty('disabled', false))
      await act(async () => { send.click(); send.click() })
      await waitFor(() => expect(accept).toBeDefined())
      expect(submissions).toHaveLength(1)
      if (mode === 'editing') fireEvent.change(input, {target:{value:'下一条'}})
      if (mode.endsWith('retyped')) {
        fireEvent.change(input, {target:{value:''}})
        fireEvent.change(input, {target:{value:'第一条'}})
      }
      await act(async () => accept!())
      if (mode === 'full_retyped') {
        expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '第一条')
        expect(Object.keys(drafts.entries())).toHaveLength(MAX_DRAFTS)
        return
      }
      await waitFor(() => expect(sessionStorage.getItem('morrow.selected.ws_1')).toBe(created.session_id))
      expect(drafts.readDraft('ws_1', created.session_id).origin).toBeUndefined()
      expect(screen.getByLabelText('消息输入')).toHaveProperty('value', mode === 'editing' ? '下一条' : mode === 'retyped' ? '第一条' : '')
      if (mode === 'full') expect(Object.keys(drafts.entries())).toHaveLength(MAX_DRAFTS)
    } finally { vi.unstubAllGlobals() }
  })

  it('sends the current input even when all twenty draft slots are in use', async () => {
    const drafts = new DraftStorage(sessionStorage)
    for (let index = 0; index < MAX_DRAFTS; index += 1) drafts.write('ws_1', `draft_${index}`, `草稿 ${index}`)
    const persist = vi.fn(async () => created)
    const sent: InteractionInput[] = []
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async (input, init) => {
      if (String(input).endsWith('/chat-settings')) return settingsResponse()
      if (String(input).endsWith('/providers')) return providerResponse()
      sent.push(JSON.parse(String(init?.body)))
      return Response.json({receipt:{status:'queued', client_message_id:sent[0].client_message_id}})
    }})
    const selected = vi.fn(() => window.dispatchEvent(new Event('morrow:before-workspace-switch', {cancelable:true})))
    await act(async () => root.render(<DraftSession client={client} workspace="ws_1" draftId="draft_extra"
      capabilities={capabilities} drafts={drafts} onPersistSession={persist} onSelectSession={selected}
      onSessionUpserted={() => {}}/>))
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('消息输入'), '超额草稿')
    expect((await screen.findByRole('alert')).textContent).toContain('已保留 20 个')
    await user.click(screen.getByRole('button',{name:'发送'}))
    expect(sent.map(item => item.text)).toEqual(['超额草稿'])
    expect(selected).toHaveReturnedWith(true)
    expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '')
    expect(selected).toHaveBeenCalledWith(created.session_id)
    expect(Object.keys(drafts.entries())).toHaveLength(MAX_DRAFTS)
    expect(drafts.read('ws_1', 'draft_19')).toBe('草稿 19')
  })

  it.each(['keyboard', 'menu'])('retains the admitted plan and the edited target after a lost reply: %s', async entry => {
    const sent: PlanWorkflowRequestWire[] = []
    const client = new ApiClient({baseUrl:'',token:'',fetchImpl: async (input, init) => {
      const url = String(input)
      if (url.endsWith('/chat-settings')) return settingsResponse()
      if (url.endsWith('/providers')) return providerResponse()
      if (url.includes('/task-plan/commands/')) {
        expect(url.endsWith(sent[0].command_id)).toBe(true)
        return Response.json({command_id: sent[0].command_id, status:'succeeded', result_draft_id:'wdraft_first'})
      }
      if (url.endsWith('/task-plan')) {
        sent.push(JSON.parse(String(init?.body)))
        throw new TypeError('reply lost')
      }
      throw new Error('unexpected route')
    }})
    const drafts = new DraftStorage(sessionStorage)
    const persist = vi.fn(async () => created)
    const selected = vi.fn()
    const render = async (key: string) => act(async () => root.render(<DraftSession key={key} client={client} workspace="ws_1" draftId="draft_plan"
      capabilities={workflowCapabilities} drafts={drafts} onPersistSession={persist} onSelectSession={selected} onSessionUpserted={() => {}} />))
    const user = userEvent.setup()
    await render('first')
    await user.type(screen.getByLabelText('消息输入'), '/workflow 目标 A')
    if (entry === 'keyboard') await user.keyboard('{Enter}')
    else {
      await user.click(screen.getByRole('button',{name:/生成工作流计划.*\/workflow/}))
      expect(sent).toHaveLength(0)
      expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '/workflow 目标 A')
      await user.click(screen.getByRole('button',{name:'发送'}))
    }
    await screen.findByRole('alert')
    expect(sent[0].task.objective).toBe('目标 A')
    await user.clear(screen.getByLabelText('消息输入'))
    await user.type(screen.getByLabelText('消息输入'), '/workflow 目标 B')

    await render('refresh')
    expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '/workflow 目标 B')
    await user.click(screen.getByRole('button',{name:'核对并打开原计划'}))
    await waitFor(() => expect(selected).toHaveBeenCalledWith(created.session_id, 'wdraft_first'))
    expect(sent).toHaveLength(1)
    expect(drafts.read('ws_1',created.session_id)).toBe('/workflow 目标 B')
  })

  it.each(['rejected', 'late_admission', 'manual_discard'])('settles an unknown original plan: %s', async mode => {
    const sent: PlanWorkflowRequestWire[] = []
    const discarded: string[] = []
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async (input, init) => {
      const url = String(input)
      if (url.endsWith('/chat-settings')) return settingsResponse()
      if (url.endsWith('/providers')) return providerResponse()
      if (url.endsWith('/discard')) {
        discarded.push(url.split('/').at(-2)!)
        const operation = mode === 'late_admission' ? {command_id: sent[0].command_id, status:'running'} : null
        return Response.json({operation})
      }
      if (url.includes('/task-plan/commands/')) return Response.json({error:{code:'not_found', message:'missing'}}, {status:404})
      if (url.endsWith('/task-plan')) {
        const request = JSON.parse(String(init?.body)) as PlanWorkflowRequestWire
        sent.push(request)
        if (sent.length === 1) throw new TypeError('request result unknown')
        if (request.task.objective === '目标 A') {
          return Response.json({error:{code:'unavailable', message:'未接纳', admission:'rejected'}}, {status:503})
        }
        return Response.json({command_id: request.command_id, status:'succeeded', result_draft_id:'wdraft_first'})
      }
      throw new Error('unexpected route')
    }})
    const drafts = new DraftStorage(sessionStorage)
    const selected = vi.fn()
    await act(async () => root.render(<DraftSession client={client} workspace="ws_1" draftId="draft_plan"
      capabilities={workflowCapabilities} drafts={drafts} onPersistSession={async () => created}
      onSelectSession={selected} onSessionUpserted={() => {}} />))
    const user = userEvent.setup()
    const input = screen.getByLabelText('消息输入')
    await user.type(input, '/workflow 目标 A')
    await user.click(screen.getByRole('button', {name:'发送'}))
    await screen.findByRole('alert')
    await user.clear(input)
    await user.type(input, '/workflow 目标 B')
    await user.click(screen.getByRole('button',{
      name: mode === 'manual_discard' ? '核对并放弃未接纳计划' : '核对并打开原计划',
    }))
    if (mode === 'late_admission') {
      expect(selected).toHaveBeenCalledWith(created.session_id, mode === 'late_admission' ? null : 'wdraft_first')
      expect(drafts.read('ws_1', created.session_id)).toBe('/workflow 目标 B')
      expect(sent).toEqual([sent[0], sent[0]])
    } else {
      expect(selected).not.toHaveBeenCalled()
      await user.click(screen.getByRole('button', {name:'发送'}))
      expect(selected).toHaveBeenCalledWith(created.session_id, mode === 'late_admission' ? null : 'wdraft_first')
      expect(sent.at(-1)?.task.objective).toBe('目标 B')
      expect(sent.at(-1)?.command_id).not.toBe(sent[0].command_id)
      if (mode === 'manual_discard') expect(sent).toHaveLength(2)
      else expect(sent[1]).toEqual(sent[0])
    }
    expect(discarded).toEqual([sent[0].command_id])
  })

  it.each([true, false])('restores explicit model and permission choices without falling back: sandbox available = %s', async available => {
    const drafts = new DraftStorage(sessionStorage)
    const sent: InteractionInput[] = []
    let changed = false
    const alternative = {provider_id:'demo', model_id:'m2'}
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async (input, init) => {
      const url = String(input)
      if (url.endsWith('/chat-settings')) {
        const view = await settingsResponse().json()
        return Response.json({...view, permission_presets: [...view.permission_presets,
          {preset:'auto-sandboxed', label:'原生沙箱自动执行', available: !changed || available},
        ]})
      }
      if (url.endsWith('/providers')) return Response.json({providers:[
        {provider_id:'demo', credential_status:'unchecked', models:[{model_id:'demo'}, ...(!changed || available ? [{model_id:'m2'}] : [])]},
      ]})
      sent.push(JSON.parse(String(init?.body)))
      return Response.json({receipt:{status:'queued', client_message_id:sent.at(-1)!.client_message_id}}, {status:202})
    }})
    const render = (id: string) => act(async () => root.render(<DraftSession key={id} client={client} workspace="ws_1" draftId={id}
      capabilities={capabilities} drafts={drafts} onPersistSession={async () => created}
      onSelectSession={() => {}} onSessionUpserted={() => {}} />))
    const user = userEvent.setup()
    await render('draft_original')
    await user.click(screen.getByRole('button', {name: /^首轮模型/}))
    await user.click(screen.getByRole('button', {name: /^m2/}))
    await user.click(screen.getByLabelText(/^首轮权限：/))
    await user.click(screen.getByRole('button', {name: /沙箱执行/}))
    await user.type(screen.getByLabelText('消息输入'), '原稿')
    await render('draft_other')
    expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '')
    changed = true
    await render('draft_original')
    expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '原稿')
    expect(screen.getByRole('button', {name: /^首轮模型/}).textContent).toContain('m2')
    expect(screen.getByLabelText(/^首轮权限：/).textContent).toContain('沙箱执行')
    await user.click(screen.getByRole('button',{name:'发送'}))
    if (available) {
      expect(sent[0].settings).toMatchObject({model:alternative, permission:'auto-sandboxed'})
    } else {
      expect(sent).toHaveLength(0)
      expect(screen.getByText('所选权限模式已不可用，请重新选择首轮权限。')).toBeDefined()
    }
  })

  it('does not switch away from a new draft on a late response', async () => {
    let finish!: (response: Response) => void
    const reply = new Promise<Response>(resolve => {finish = resolve})
    const send = vi.fn((_input: InteractionInput) => reply)
    const client = new ApiClient({baseUrl:'',token:'',fetchImpl: async (input, init) => {
      if (String(input).endsWith('/chat-settings')) return settingsResponse()
      if (String(input).endsWith('/providers')) return providerResponse()
      return send(JSON.parse(String(init?.body)))
    }})
    const drafts = new DraftStorage(sessionStorage)
    const selected = vi.fn()
    const upserted = vi.fn()
    const render = (draftId: string) => root.render(<DraftSession key={draftId} client={client} workspace="ws_1" draftId={draftId}
      capabilities={capabilities} drafts={drafts} onPersistSession={async () => created} onSelectSession={selected} onSessionUpserted={upserted} />)
    await act(async () => render('draft_a'))
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('消息输入'),'版本 A')
    await user.click(screen.getByRole('button',{name:'发送'}))
    expect(send).toHaveBeenCalledOnce()
    await act(async () => render('draft_b'))
    expect((screen.getByLabelText('消息输入') as HTMLTextAreaElement).value).toBe('')
    await act(async () => finish(Response.json({receipt:{status:'queued', client_message_id:send.mock.calls[0][0].client_message_id}},{status:202})))
    expect(upserted).toHaveBeenCalledWith(created)
    expect(selected).not.toHaveBeenCalled()
  })

  it('reflects queue pause/continue via auto sync and manual refresh', async () => {
    let socket: { onmessage: ((event: { data: string }) => void) | null } | null = null
    class QueueSocket {
      onmessage: ((event: { data: string }) => void) | null = null
      constructor() {
        socket = this
        queueMicrotask(() => this.onmessage?.({
          data: JSON.stringify({
            type: 'hello', workspace_id: 'ws_1', session_id: created.session_id,
            stream_epoch: 'test', sequence: 0,
          }),
        }))
      }
      send() {}
      close() {}
    }
    vi.stubGlobal('WebSocket', QueueSocket)

    let queueState = { items: [], revision: 1, paused: false, active_agent_run_id: null }
    let summaryRevision = 'rev_1'
    let workbenchCalls = 0

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/capabilities')) return Response.json({
          ...capabilities,
          features: { chat: { available: true }, workflow_chat_routing: { available: false } },
        })
        if (url.endsWith('/settings') && !url.endsWith('/computer-use/settings')) {
          const settings = { model: { provider_id: 'demo', model_id: 'demo' }, generation: null, permission: 'manual' }
          const document = { settings, revision: 1 }
          return Response.json({
            effective: settings, documents: { session: document, workspace: document, global: document },
            sources: { model: { scope: 'session' }, generation: { scope: 'session' }, permission: { scope: 'session' } },
            permission_presets: [{ preset: 'manual', label: '普通写入与命令直接执行', available: true }],
          })
        }
        if (url.endsWith('/providers')) return providerResponse()
        if (url.endsWith('/' + created.session_id)) return Response.json({ session: created })
        if (url.endsWith('/workflow-interactions')) return Response.json({ items: [], next_cursor: null })
        if (url.endsWith('/recovery')) return Response.json({
          workspace_id: 'ws_1', session_id: created.session_id, owner: 'chat', state: 'ok',
          summary: '', detail: '', actions: [],
        })
        if (url.endsWith('/snapshot')) return Response.json({
          session: created, stream_epoch: 'test', sequence: 0, event_cursor: 0, draft: null,
          timeline: { items: [], next_cursor: null, has_more: false, bytes: 0 },
          queue: queueState,
          execution: {
            owner: 'chat', state: 'idle', workflow_run_id: null, planning_operation_id: null,
            allowed_actions: [], accepts_chat_input: true, node_run_ids: [], executions: [], revision: queueState.revision,
          },
        })
        if (url.endsWith('/task-plan/summary')) {
          return Response.json({ revision: summaryRevision })
        }
        if (url.endsWith('/task-plan?view=workbench')) {
          workbenchCalls += 1
          return Response.json({
            binding: null, draft: null, version: null, operations: [], generation: null,
            execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] },
            run: null, candidate: null, ownership: null, plan: null, allowed_actions: [],
            control: { state: 'none', allowed_intents: [], hint: '', resume_available: false, cancel_available: false, start_available: false, repair_available: false, target: { workflow_run_id: null, run_status: null, run_row_version: null, pause_requested: false, planning_operation_id: null, binding_id: null, binding_mode: null, draft_id: null, draft_version: null, execution_digest: null }, allowed_actions: [] },
            summary_revision: summaryRevision,
          })
        }
        return new Response(null, { status: 404 })
      },
    })

    const store = new SyncStore({ client, token: '' })
    try {
      await act(async () => store.start())
      await act(async () => root.render(
        <ChatWorkspace client={client} store={store} workspaceId="ws_1" cursor={0}
          selected={created.session_id} onSelectSession={() => {}} onCreateSession={async () => {}}
          onSessionUpserted={() => {}} onSettings={() => {}} onWorkflowEdit={() => {}} onNavigate={() => {}} />,
      ))
      expect(screen.queryByLabelText('发送目标')).toBeNull()
      await waitFor(() => expect(workbenchCalls).toBe(1))
      expect(screen.queryByRole('button', {name: '继续队列'})).toBeNull()
      queueState = {items: [], revision: 2, paused: true, active_agent_run_id: null}
      summaryRevision = 'rev_2'
      await act(async () => socket?.onmessage?.({data: JSON.stringify({
        type: 'queue_changed', sequence: 1, workspace_id: 'ws_1', session_id: created.session_id,
        stream_epoch: 'test', payload: {},
      })}))
      expect(await screen.findByRole('button', {name: '继续队列'})).toBeDefined()
      await waitFor(() => expect(workbenchCalls).toBe(2))
      queueState = {items: [], revision: 3, paused: false, active_agent_run_id: null}
      summaryRevision = 'rev_3'
      await act(async () => socket?.onmessage?.({data: JSON.stringify({
        type: 'queue_changed', sequence: 2, workspace_id: 'ws_1', session_id: created.session_id,
        stream_epoch: 'test', payload: {},
      })}))
      await waitFor(() => expect(screen.queryByRole('button', {name:'继续队列'})).toBeNull())
      await waitFor(() => expect(workbenchCalls).toBe(3))
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('resumes editMessage attachment clones per item reusing cloneCommandId, blocks send until complete, and opens child session', async () => {
    const user = userEvent.setup()
    let socket: { onmessage: ((event: { data: string }) => void) | null } | null = null
    class EditSocket {
      onmessage: ((event: { data: string }) => void) | null = null
      constructor(url = '') {
        socket = this
        const sid = url.includes(childSession.session_id) ? childSession.session_id : created.session_id
        queueMicrotask(() => this.onmessage?.({
          data: JSON.stringify({
            type: 'hello', workspace_id: 'ws_1', session_id: sid,
            stream_epoch: 'test', sequence: 0,
          }),
        }))
      }
      send() {}
      close() {}
    }
    vi.stubGlobal('WebSocket', EditSocket)

    const childSession: SessionWire = {
      ...created,
      session_id: 'ses_edit_child',
      parent_session_id: created.session_id,
    }
    const cloneCalls: Array<{ attId: string; targetSid: string; cmdId: string }> = []
    let failSecondOnce = true
    const mem = new Map<string, string>()
    const storeStorage = new SafeStorage('session', () => ({
      get length() { return mem.size },
      clear: () => mem.clear(),
      key: i => [...mem.keys()][i] ?? null,
      getItem: k => mem.get(k) ?? null,
      setItem: (k, v) => { mem.set(k, v) },
      removeItem: k => { mem.delete(k) },
    }))
    const pendingOps = new PendingOperationsStore({ storage: storeStorage })
    const selectedSessions: string[] = []

    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined
        if (url.endsWith('/capabilities')) return Response.json({ ...capabilities, features: { chat: { available: true } } })
        if (url.endsWith('/settings') && !url.endsWith('/computer-use/settings')) {
          const view = await settingsResponse().json()
          return Response.json({ ...view, sources: { model: { scope: 'session' }, permission: { scope: 'session' } } })
        }
        if (url.endsWith('/providers')) return providerResponse()
        if (url.endsWith('/' + created.session_id)) return Response.json({ session: created })
        if (url.endsWith('/' + childSession.session_id)) return Response.json({ session: childSession })
        if (url.endsWith('/workflow-interactions')) return Response.json({ items: [], next_cursor: null })
        if (url.endsWith('/recovery')) {
          return Response.json({ workspace_id: 'ws_1', session_id: created.session_id, owner: 'chat', state: 'ok', summary: '', detail: '', actions: [] })
        }
        if (url.includes('/snapshot')) {
          const isChild = url.includes(childSession.session_id)
          return Response.json({
            session: isChild ? childSession : created,
            stream_epoch: 'test',
            sequence: 0,
            event_cursor: 0,
            draft: null,
            timeline: {
              items: isChild ? [] : [{
                item_id: 'item_u1',
                kind: 'user_message',
                workspace_id: 'ws_1',
                session_id: created.session_id,
                order_key: [1, 1, 1, 'item_u1'],
                revision: 1,
                source: { record_id: 'rec_u1' },
                content: '带两个附件编辑',
                content_ref: null,
                actions: { edit_fork: { available: true, reason_code: null } },
                attachments: [
                  { attachment_id: 'att_1', name: 'a.txt', kind: 'text', mime: 'text/plain', size_bytes: 10 },
                  { attachment_id: 'att_2', name: 'b.txt', kind: 'text', mime: 'text/plain', size_bytes: 20 },
                ],
              }],
              next_cursor: null,
              has_more: false,
              bytes: 0,
            },
            queue: { items: [], revision: 1, paused: false, active_agent_run_id: null },
            execution: {
              owner: 'chat', state: 'idle', workflow_run_id: null, planning_operation_id: null,
              allowed_actions: [], accepts_chat_input: true, node_run_ids: [], executions: [], revision: 1,
            },
          })
        }
        if (url.includes('/content/')) return Response.json({ content: '带两个附件编辑' })
        if (url.endsWith('/fork')) return Response.json({ session: childSession })
        if (url.endsWith('/clone')) {
          const attId = url.includes('/att_1/') ? 'att_1' : 'att_2'
          cloneCalls.push({ attId, targetSid: body.target_session, cmdId: body.command_id })
          if (attId === 'att_2' && failSecondOnce) {
            failSecondOnce = false
            return Response.json({ error: { code: 'unavailable', message: 'copy_fail' } }, { status: 500 })
          }
          return Response.json({
            attachment_id: `cloned_${attId}`,
            name: attId === 'att_1' ? 'a.txt' : 'b.txt',
            kind: 'text',
            mime: 'text/plain',
            size_bytes: 10,
            status: 'ready',
            state: 'ready',
            revision: 1,
          })
        }
        if (url.includes('/attachments/cloned_')) {
          const attId = url.includes('cloned_att_1') ? 'att_1' : 'att_2'
          return Response.json({
            attachment_id: `cloned_${attId}`,
            name: attId === 'att_1' ? 'a.txt' : 'b.txt',
            kind: 'text',
            mime: 'text/plain',
            size_bytes: 10,
            status: 'ready',
            state: 'ready',
            revision: 1,
          })
        }
        if (url.endsWith('/attachments')) return Response.json({ attachments: [] })
        if (url.endsWith('/task-plan/summary')) return Response.json({ revision: 'rev_1' })
        if (url.endsWith('/task-plan?view=workbench')) {
          return Response.json({
            binding: null, draft: null, version: null, operations: [], generation: null,
            execution: { allowed: false, digest: null, draft_id: null, draft_version: null, blockers: [], frozen_selections: [] },
            run: null, candidate: null, ownership: null, plan: null, allowed_actions: [],
            control: { state: 'none', allowed_intents: [], hint: '', resume_available: false, cancel_available: false, start_available: false, repair_available: false, target: { workflow_run_id: null, run_status: null, run_row_version: null, pause_requested: false, planning_operation_id: null, binding_id: null, binding_mode: null, draft_id: null, draft_version: null, execution_digest: null }, allowed_actions: [] },
            summary_revision: 'rev_1',
          })
        }
        return new Response(null, { status: 404 })
      },
    })

    const store = new SyncStore({ client, token: '' })
    try {
      await act(async () => store.start())
      await act(async () => root.render(
        <ChatWorkspace client={client} store={store} workspaceId="ws_1" cursor={0}
          storage={storeStorage} pendingOperations={pendingOps} activeCoreInstanceId="core_1"
          selected={created.session_id}
          onSelectSession={(_ws, sid) => selectedSessions.push(sid)}
          onCreateSession={async () => {}} onSessionUpserted={() => {}} onSettings={() => {}}
          onWorkflowEdit={() => {}} onNavigate={() => {}} />,
      ))

      await screen.findByText('带两个附件编辑')
      await user.click(screen.getByRole('button', { name: '编辑到新对话' }))
      await user.click(await screen.findByRole('button', { name: '确认从空白对话开始' }))

      await waitFor(() => expect(screen.getByText('待复制附件尚未完成，完成前暂不可自动发送')).toBeDefined())
      expect(cloneCalls.map(c => c.attId)).toEqual(['att_1', 'att_2'])
      const failedAtt2CmdId = cloneCalls[1]!.cmdId
      const sendBtn = screen.getByRole<HTMLButtonElement>('button', { name: /^发送/ })
      expect(sendBtn.disabled).toBe(true)

      // Open the created child session while att_2 is still pending -> send stays blocked there too!
      await user.click(screen.getByRole('button', { name: '打开已创建的新对话' }))
      expect(selectedSessions).toContain('ses_edit_child')
      await act(async () => root.render(
        <ChatWorkspace client={client} store={store} workspaceId="ws_1" cursor={0}
          storage={storeStorage} pendingOperations={pendingOps} activeCoreInstanceId="core_1"
          selected={childSession.session_id}
          onSelectSession={(_ws, sid) => selectedSessions.push(sid)}
          onCreateSession={async () => {}} onSessionUpserted={() => {}} onSettings={() => {}}
          onWorkflowEdit={() => {}} onNavigate={() => {}} />,
      ))

      await waitFor(() => expect(screen.getByText('待复制附件尚未完成，完成前暂不可自动发送')).toBeDefined())
      expect(screen.getByRole<HTMLButtonElement>('button', { name: /^发送/ }).disabled).toBe(true)

      // Retry unfinished attachments -> clones ONLY att_2 with exact same cloneCommandId, then lifts send block!
      await user.click(screen.getByRole('button', { name: '重试未完成附件' }))
      await waitFor(() => expect(cloneCalls).toHaveLength(3))
      expect(cloneCalls[2]).toEqual({ attId: 'att_2', targetSid: 'ses_edit_child', cmdId: failedAtt2CmdId })
      await waitFor(() => expect(screen.queryByText('待复制附件尚未完成，完成前暂不可自动发送')).toBeNull())
      expect(screen.getByLabelText<HTMLTextAreaElement>('消息输入').value).toBe('带两个附件编辑')
      await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: '发送' }).disabled).toBe(false))
      void socket
    } finally {
      store.stop()
      vi.unstubAllGlobals()
    }
  })
})
