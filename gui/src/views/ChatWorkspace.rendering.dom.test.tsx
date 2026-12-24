// @vitest-environment jsdom
import {act, cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react'
import type {ComponentProps} from 'react'
import {afterEach, expect, it, vi} from 'vitest'
import type {ActivityItem} from '../api/activity'
import type {InteractionInput, TaskAcceptanceCandidate, TimelineItem, WorkflowCardView} from '../api/chat'
import type {ApprovalWire, SessionLineageWire, SessionWire, TaskRunWire} from '../api/types'
import isolatedApproval from '../parallel-fixtures/workflow-origin-approval-http.json'
import {ApiClient} from '../api/client'
import {ChatStore, scheduleReplyPaint, type ChatSocket} from '../state/chat'
import {SyncStore} from '../state/sync'
import {ChatWorkspace} from './ChatWorkspace'

const parsedHistory = vi.hoisted(() => [] as string[])
vi.mock('react-markdown', async importOriginal => {
  const markdown = await importOriginal<typeof import('react-markdown')>()
  type Props = ComponentProps<typeof markdown.default>
  type Plugins = NonNullable<Props['remarkPlugins']>
  const inspect = () => (_tree: unknown, file: {value: unknown}) => {
    if (String(file.value).startsWith('history-fixture-')) parsedHistory.push(String(file.value))
  }
  const observed = new WeakMap<Plugins, Plugins>()
  const defaultPlugins: Plugins = []
  return {...markdown, default: (props: Props) => {
    const plugins = props.remarkPlugins ?? defaultPlugins
    let withObserver = observed.get(plugins)
    if (!withObserver) {
      withObserver = [...plugins, inspect]
      observed.set(plugins, withObserver)
    }
    return <markdown.default {...props} remarkPlugins={withObserver}/>
  }}
})

const workspace = 'ws_render'
const session: SessionWire = {
  session_id: 'ses_render', lifecycle: 'active', health: 'ok', current_task_run_id: null,
  created_at: '2026-09-16T00:00:00Z', updated_at: '2026-09-16T00:00:00Z', parent_session_id: null,
}
const scope = {workspace_id: workspace, session_id: session.session_id}

function message(id: string, order: number, content: string | null): TimelineItem {
  return {
    ...scope, item_id: id, kind: 'assistant_message', order_key: [order, 1, 1, id],
    revision: 1, source: {record_id: id}, content, content_ref: content === null ? `/content/${id}` : null,
  }
}

const workflowCard: WorkflowCardView = {
  client_message_id:'card', position:1, text:'工作流任务示例', status:'settled', workflow_run_id:'wrun_fixture',
  task_run_id:'task_fixture', run_status:'completed', outcome:{summary:'已验证结果', task_status:'accepted'},
  workflow:{workflow_definition_id:'sample', workflow_revision_id:'wrev_fixture'},
}

function mountChat(initial: TimelineItem[], options: {
  activity?: boolean; cards?: WorkflowCardView[]; settingsFail?: boolean; rejectsSend?: boolean
  acceptance?: TaskAcceptanceCandidate; holdHello?: boolean
} = {}) {
  let items = initial
  let sequence = 0
  let snapshotReads = 0
  let holdSnapshots = false
  let chatSockets = 0
  let settingsReads = 0
  let sent: InteractionInput | undefined
  let cards = options.cards ?? []
  let approvals: ApprovalWire[] = []
  let activitySocket: Socket | undefined
  let activitySequence = 0
  let activeTask = options.acceptance?.task
  let socket: Socket | undefined
  class Socket {
    onopen?: () => void
    onmessage?: (event: {data: string}) => void

    constructor() { queueMicrotask(() => this.onopen?.()) }
    send(raw: string) {
      if (JSON.parse(raw).activity_schema === 1) {
        activitySocket = this
        this.onmessage?.({data: JSON.stringify({type:'heartbeat', stream_epoch:'activity', sequence:0})})
        return
      }
      chatSockets++
      socket = this
      if (!options.holdHello) this.hello()
    }
    hello() {
      this.onmessage?.({data: JSON.stringify({...scope, type: 'hello', stream_epoch: 'test', sequence})})
    }
    close() {}
  }
  vi.stubGlobal('WebSocket', Socket)
  const client = new ApiClient({baseUrl: '', token: '', fetchImpl: async (input, init) => {
    const url = String(input)
    if (url.endsWith('/capabilities')) return Response.json({
      workspace_id: workspace, interaction_protocol_version: 1, execution_ready: true,
      features: {chat: {available: true}}, limits: {text_chars: 8000},
      activity_stream: options.activity ? {schema:1} : undefined,
    })
    if (url.includes('/snapshot')) {
      snapshotReads++
      if (holdSnapshots) return new Promise(() => {})
      return Response.json({
        session, stream_epoch: 'test', sequence, event_cursor: 0, draft: null,
        timeline: {items, next_cursor: null, has_more: false, bytes: 0},
        queue: {items: [], revision: 1, paused: false, active_agent_run_id: null},
        activity_epoch:'activity', activity_sequence:0, activities:[],
        acceptance_tasks: activeTask?.status === 'ready_for_acceptance' ? [options.acceptance] : [],
      })
    }
    if (url.endsWith('/activities')) return Response.json({items:[], truncated:false})
    if (url.includes('/approvals?')) return Response.json({approvals})
    if (url.includes('/workflow-interactions')) return Response.json({items: cards, next_cursor: null})
    if (url.endsWith('/providers')) return Response.json({
      providers:[{provider_id:'test', credential_status:'available', models:[{model_id:'offline'}]}],
    })
    if (url.endsWith(`/${session.session_id}/settings`)) {
      settingsReads++
      if (options.settingsFail && settingsReads === 1) return new Response(null, {status:503})
      const settings = {model:{provider_id:'test', model_id:'offline'}, generation:null, permission:'manual'}
      const document = {settings, revision:1}
      return Response.json({effective:settings, sources:{model:{scope:'session'}},
        documents:{session:document, workspace:document, global:document},
        permission_presets:[{preset:'manual', label:'手动', available:true}]})
    }
    if (url.endsWith('/interactions') && init?.method === 'POST') {
      sent = JSON.parse(String(init.body))
      if (options.rejectsSend) return Response.json({error:{code:'offline', message:'发送未接纳', admission:'rejected'}}, {status:503})
    }
    if (url.endsWith('/discard')) return Response.json({receipt:null})
    if (activeTask && url === `/v1/tasks/${activeTask.task_run_id}/resume`) {
      activeTask = {...activeTask, status:'open', row_version:activeTask.row_version + 1}
      return Response.json({result:{task:activeTask}})
    }
    if (url.includes('/content/')) return Response.json({content: `history-fixture-full **${url.split('/').at(-1)}**`})
    return new Response(null, {status: 404})
  }})
  const store = new SyncStore({client, token: ''})
  const view = render(<ChatWorkspace client={client} store={store} workspaceId={workspace} cursor={0}
    selected={session.session_id} onSelectSession={() => {}} onCreateSession={async () => {}}
    onSessionUpserted={() => {}} onSettings={() => {}} onWorkflowEdit={() => {}} onNavigate={() => {}}/>)
  return {
    ...view,
    ready: () => waitFor(() => expect(socket).toBeDefined()),
    sockets: () => chatSockets,
    connect: () => act(() => socket!.hello()),
    snapshotReads: () => snapshotReads,
    holdSnapshots: () => {holdSnapshots = true},
    showCards: (next: WorkflowCardView[]) => {cards = next},
    showApprovals: (next: ApprovalWire[]) => act(async () => {
      approvals = next
      await store.refreshPendingApprovals()
    }),
    sendActivity: (item: ActivityItem) => act(async () => {
      activitySocket!.onmessage?.({data: JSON.stringify({...scope, stream_epoch:'activity',
        type:'activity_upsert', sequence:++activitySequence, payload:{item}})})
    }),
    activityReady: () => waitFor(() => expect(activitySocket).toBeDefined()),
    getSent: () => sent,

    showSnapshot: (next: TimelineItem[]) => { items = next },
    send: (type: string, messageId?: string, text?: string) => act(async () => {
      socket!.onmessage?.({data: JSON.stringify({
        ...scope, type, stream_epoch: 'test', sequence: ++sequence,
        message_id: messageId, payload: text === undefined ? {} : {text},
      })})
    }),
  }
}

afterEach(() => {
  cleanup()
  sessionStorage.clear()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  parsedHistory.length = 0
})

it.each([1, 50])('keeps %i mounted history bodies out of input and live Markdown processing', async count => {
  const history = Array.from({length: count}, (_, index) =>
    message(`item_${index}`, index + 1, `history-fixture-${index} **body**`))
  const chat = mountChat(history)
  await chat.ready()
  expect(chat.container.querySelectorAll('[data-kind="assistant_message"] .chat-markdown strong').length).toBe(count)
  for (let index = 0; index < count; index++) expect(screen.getByText(`history-fixture-${index}`)).toBeDefined()
  expect(new Set(parsedHistory)).toEqual(new Set(history.map(item => item.content)))
  const input = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
  expect(input.disabled).toBe(false)

  parsedHistory.length = 0
  fireEvent.change(input, {target: {value: '新的草稿'}})
  expect(input.value).toBe('新的草稿')
  const onInput = parsedHistory.length

  parsedHistory.length = 0
  await chat.send('reply_delta', 'reply', '实时 **一**')
  expect((await screen.findByText('一')).tagName).toBe('STRONG')
  const onDelta = parsedHistory.length

  await chat.send('reply_delta', 'reply', '，二🙂')
  await waitFor(() => expect(chat.container.querySelector('[data-kind="reply-draft"]')?.textContent).toContain('实时 一，二🙂'))
  chat.showSnapshot([...history, message('reply', count + 1, '实时 **一**，二🙂')])
  await chat.send('reply_committed', 'reply')
  await waitFor(() => expect(chat.container.querySelector('[data-kind="reply-draft"]')).toBeNull())
  expect(chat.container.querySelector('[data-item-id="reply"]')?.textContent).toContain('实时 一，二🙂')
  expect({onInput, onDelta}).toEqual({onInput: 0, onDelta: 0})
})

it('renders a revised message and replaces the expanded body when another opens', async () => {
  const stable = message('item_stable', 1, 'history-fixture-stable **original**')
  const first = message('record-first', 2, null)
  const second = message('record-second', 3, null)
  const chat = mountChat([stable, first, second])
  await chat.ready()
  const [firstButton, secondButton] = screen.getAllByRole('button', {name: '加载完整正文'})
  fireEvent.click(firstButton)
  expect((await screen.findByText('record-first')).tagName).toBe('STRONG')
  fireEvent.click(secondButton)
  expect((await screen.findByText('record-second')).tagName).toBe('STRONG')
  expect(screen.queryByText('record-first')).toBeNull()

  parsedHistory.length = 0
  const revised = 'history-fixture-stable **revised**'
  chat.showSnapshot([{...stable, revision: 2, content: revised}, first, second])
  await chat.send('queue_changed')
  expect((await screen.findByText('revised')).tagName).toBe('STRONG')
  expect(screen.queryByText('original')).toBeNull()
  expect(parsedHistory).toContain(revised)
})


it('buffers hidden replies until the first visible paint and flushes terminal frames while hidden', async () => {
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  let paint: FrameRequestCallback | undefined
  const request = vi.spyOn(window, 'requestAnimationFrame').mockImplementation(callback => {paint = callback; return 42})
  const cancel = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {paint = undefined})
  const socket: ChatSocket = {onopen:null,onclose:null,onmessage:null,send:vi.fn(),close:vi.fn()}
  const client = new ApiClient({baseUrl: '', token: '', fetchImpl: async input => Response.json(
    String(input).endsWith('/snapshot') ? {
      stream_epoch:'test', sequence:0, draft:null, timeline:{items:[],next_cursor:null},
      queue:{items:[],revision:1,paused:false,active_agent_run_id:null},
    } : {items:[],next_cursor:null},
  )})
  const store = new ChatStore(client, workspace, session.session_id, () => socket, undefined, scheduleReplyPaint)
  const send = (sequence: number, type: string, text = '') => socket.onmessage?.({data:JSON.stringify({
    ...scope, sequence, type, stream_epoch:'test', message_id:'reply', payload:{text},
  })})
  try {
    await store.start()
    send(0, 'hello')
    const notify = vi.fn()
    store.subscribe(notify)
    send(1, 'reply_delta', '一')
    expect(request).toHaveBeenCalledTimes(1)
    visibility.mockReturnValue('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    expect(cancel).toHaveBeenCalledWith(42)
    send(2, 'reply_delta', '二')
    expect(notify).not.toHaveBeenCalled()
    expect(store.getState().snapshot?.draft).toBeNull()

    visibility.mockReturnValue('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    expect(request).toHaveBeenCalledTimes(2)
    paint?.(0)
    expect(notify).toHaveBeenCalledTimes(1)
    expect(store.getState().snapshot?.draft?.text).toBe('一二')

    visibility.mockReturnValue('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    send(3, 'reply_delta', '三')
    expect(notify).toHaveBeenCalledTimes(1)
    send(4, 'reply_committed')
    expect(notify).toHaveBeenCalledTimes(2)
    expect(store.getState().snapshot?.draft?.text).toBe('一二三')
    expect(request).toHaveBeenCalledTimes(2)
  } finally {
    store.stop()
    visibility.mockRestore()
    request.mockRestore()
    cancel.mockRestore()
  }
})


function transcriptHeight(initial: number) {
  const element = screen.getByLabelText('对话历史')
  let height = initial
  Object.defineProperty(element, 'scrollHeight', {get: () => height})
  Object.defineProperty(element, 'clientHeight', {value:100})
  return {element, grow: () => {height += 100}}
}

const historyItem = message('old', 1, '原有消息')
const jumpLabel = '有新消息 · 返回底部'

it('returns to the bottom without reloading untrimmed history or reconnecting chat', async () => {
  const chat = mountChat([historyItem])
  await chat.ready()
  const original = screen.getByText('原有消息')
  const {element, grow} = transcriptHeight(500)
  fireEvent.scroll(element)
  grow()
  chat.showSnapshot([historyItem, message('new', 2, '新增消息')])
  await chat.send('reply_committed', 'new')
  const button = await screen.findByRole('button', {name:jumpLabel})
  const before = chat.snapshotReads()
  await act(async () => fireEvent.click(button))
  expect(element.scrollTop).toBe(600)
  expect(screen.getByText('原有消息')).toBe(original)
  expect(chat.snapshotReads()).toBe(before)
  expect(chat.sockets()).toBe(1)
  expect(screen.queryByRole('button', {name:jumpLabel})).toBeNull()
  grow()
  await chat.send('reply_delta', 'later', '继续跟随')
  await screen.findByText('继续跟随')
  expect(element.scrollTop).toBe(700)
})

it('reloads the latest page when history is trimmed', async () => {
  const chat = mountChat([historyItem])
  await chat.ready()
  const {element} = transcriptHeight(500)
  fireEvent.scroll(element)
  chat.showSnapshot(Array.from({length:502}, (_, index) => message(`new-${index}`, index + 2, null)))
  await chat.send('reply_committed')
  expect(screen.getByRole('button', {name:'返回最新历史'})).toBeTruthy()
  await act(async () => fireEvent.click(screen.getByRole('button', {name:jumpLabel})))
  expect(chat.sockets()).toBe(2)
})

it('does not report identical history from the 90-second reconciliation as new', async () => {
  vi.useFakeTimers({toFake:['setTimeout', 'clearTimeout']})
  let chat!: ReturnType<typeof mountChat>
  await act(async () => {chat = mountChat([historyItem], {cards:[workflowCard]})})
  expect(chat.sockets()).toBe(1)
  const {element} = transcriptHeight(500)
  fireEvent.scroll(element)
  const before = chat.snapshotReads()
  await act(async () => {await vi.advanceTimersByTimeAsync(90_000)})
  expect(chat.snapshotReads()).toBeGreaterThan(before)
  expect(screen.queryByRole('button', {name:jumpLabel})).toBeNull()
})

it('follows a newly visible approval to the bottom', async () => {
  const chat = mountChat([historyItem])
  await chat.ready()
  const {element} = transcriptHeight(500)
  await chat.showApprovals([{...isolatedApproval.snapshot.pending_approvals[0]!, ...scope,
    origin_session_id:scope.session_id, workflow_run_id:null} as ApprovalWire])
  expect(element.scrollTop).toBe(500)
})

it('reports a new approval while reading history even when the prior last approval stays last', async () => {
  const chat = mountChat([historyItem])
  await chat.ready()
  const approval = {...isolatedApproval.snapshot.pending_approvals[0]!, ...scope,
    origin_session_id:scope.session_id, workflow_run_id:null} as ApprovalWire
  await chat.showApprovals([approval])
  const {element} = transcriptHeight(500)
  fireEvent.scroll(element)
  expect(screen.queryByRole('button', {name:jumpLabel})).toBeNull()
  await chat.showApprovals([{...approval, approval_id:'apr_new'}, approval])
  expect(screen.getByRole('button', {name:jumpLabel})).toBeTruthy()
  expect(element.scrollTop).toBe(0)
})

it('follows a new activity to the bottom and reports a later activity while scrolled back', async () => {
  const chat = mountChat([historyItem], {activity:true})
  await chat.activityReady()
  const {element, grow} = transcriptHeight(500)
  const activity: ActivityItem = {
    schema_version:1, activity_id:'act_new', revision:1, kind:'model', state:'running', origin:'agent_loop',
    identity:{workspace_id:workspace, root_session_id:session.session_id, source_session_id:session.session_id, turn_id:'turn'},
    payload:{kind:'model', stage:'thinking'}, started_at:'2026-09-16', updated_at:'2026-09-16',
    safe_title:'模型活动', truncated:false, availability:'none',
  }
  await chat.sendActivity(activity)
  expect(element.scrollTop).toBe(500)
  element.scrollTop = 0
  fireEvent.scroll(element)
  grow()
  await chat.sendActivity({...activity, activity_id:'act_next'})
  expect(screen.getByRole('button', {name:jumpLabel})).toBeTruthy()
  expect(element.scrollTop).toBe(0)
})

it('follows a new workflow card to the bottom', async () => {
  const chat = mountChat([historyItem])
  await chat.ready()
  const {element} = transcriptHeight(500)
  chat.holdSnapshots()
  chat.showCards([workflowCard])
  await act(async () => document.dispatchEvent(new Event('visibilitychange')))
  expect(screen.getByText(workflowCard.text)).toBeTruthy()
  expect(element.scrollTop).toBe(500)
})

it('appends a follow-up to the current draft and focuses the textarea', async () => {
  const chat = mountChat([historyItem], {cards:[workflowCard]})
  await chat.ready()
  const input = screen.getByLabelText('消息输入')
  fireEvent.change(input, {target:{value:'先问一个问题'}})
  const button = await screen.findByRole('button', {name:'追问此结果'})
  button.focus()
  fireEvent.click(button)
  expect(input).toHaveProperty('value', '先问一个问题\n\n请基于这份工作流结果继续：\n已验证结果\n')
  expect(document.activeElement).toBe(input)
})

it('offers an actionable settings retry above the composer after the first read fails', async () => {
  const chat = mountChat([historyItem], {settingsFail:true})
  await chat.ready()
  const error = await screen.findByText('无法读取会话设置')
  expect(error.closest('.chat-input-options')).toBeTruthy()
  await act(async () => fireEvent.click(screen.getByRole('button', {name:'重试'})))
  expect(screen.queryByText('无法读取会话设置')).toBeNull()
  expect(screen.getByLabelText(/^权限：本机执行/)).toBeTruthy()
})

it('shows a send error alongside an unsaved draft warning', async () => {
  const chat = mountChat([historyItem], {rejectsSend:true})
  await chat.ready()
  const input = screen.getByLabelText('消息输入')
  fireEvent.change(input, {target:{value:'x'.repeat(4097)}})
  const button = screen.getByRole('button', {name:'发送'})
  await act(async () => fireEvent.click(button))
  expect(chat.getSent()?.text).toHaveLength(4097)
  expect(screen.getByText('发送未接纳')).toBeTruthy()
  expect(screen.getByText('草稿最多 4096 字符，请拆分输入。')).toBeTruthy()
})

it('dismisses the returned-for-correction notice after five seconds', async () => {
  const target = {...isolatedApproval.current_task, session_id:session.session_id} as TaskRunWire
  const chat = mountChat([historyItem], {acceptance:{task:{...target, status:'ready_for_acceptance'},
    summary:'工作流结果', workflow_run_id:null}})
  await chat.ready()
  vi.useFakeTimers({toFake:['setTimeout', 'clearTimeout']})
  await act(async () => fireEvent.click(screen.getByRole('button', {name:'退回修正'})))
  expect(screen.getByText('任务已退回修正。',{exact:false})).toBeTruthy()
  act(() => vi.advanceTimersByTime(5000))
  expect(screen.queryByText('任务已退回修正。',{exact:false})).toBeNull()
})


it('shows the pending connection banner only after 350 ms and clears it on hello', async () => {
  vi.useFakeTimers({toFake:['setTimeout', 'clearTimeout']})
  let chat!: ReturnType<typeof mountChat>
  await act(async () => {chat = mountChat([historyItem], {holdHello:true})})
  expect(chat.sockets()).toBe(1)
  act(() => vi.advanceTimersByTime(349))
  expect(screen.queryByText('连接中…')).toBeNull()
  act(() => vi.advanceTimersByTime(1))
  expect(screen.getByText('连接中…')).toBeTruthy()
  chat.connect()
  expect(screen.queryByText('连接中…')).toBeNull()
})

function mountSessionView(options: {
  sessionOverride?: Partial<SessionWire>
  items?: TimelineItem[]
  onChatSession?: (sessionId: string) => Promise<Response>
  onFork?: (body: Record<string, unknown>) => Promise<Response>
  onSelectSession?: (wsId: string, sid: string) => void
  onSessionMissing?: (wsId: string, sid: string) => void
} = {}) {
  const activeSession: SessionWire = {...session, ...options.sessionOverride}
  let currentSession = activeSession
  let currentItems = options.items ?? []
  const snapshotReads: string[] = []
  const chatSessionCalls: string[] = []
  class Socket {
    onopen?: () => void
    onmessage?: (event: {data: string}) => void
    constructor() { queueMicrotask(() => this.onopen?.()) }
    send() {
      this.onmessage?.({
        data: JSON.stringify({
          workspace_id: workspace,
          session_id: currentSession.session_id,
          type: 'hello',
          stream_epoch: 'test',
          sequence: 0,
        }),
      })
    }
    close() {}
  }
  vi.stubGlobal('WebSocket', Socket)
  const client = new ApiClient({
    baseUrl: '',
    token: '',
    fetchImpl: async (input, init) => {
      const url = String(input)
      if (url.endsWith('/capabilities')) {
        return Response.json({
          workspace_id: workspace,
          interaction_protocol_version: 1,
          execution_ready: true,
          features: {chat: {available: true}},
          limits: {text_chars: 8000},
        })
      }
      if (url.includes('/snapshot')) {
        snapshotReads.push(url)
        return Response.json({
          session: currentSession,
          stream_epoch: 'test',
          sequence: 0,
          event_cursor: 0,
          draft: null,
          timeline: {items: currentItems, next_cursor: null, has_more: false, bytes: 0},
          queue: {items: [], revision: 1, paused: false, active_agent_run_id: null},
        })
      }
      if (url.includes('/sessions/') && (!init?.method || init.method === 'GET')) {
        const tail = url.split('/sessions/')[1] ?? ''
        if (!tail.includes('/') && !tail.includes('?')) {
          chatSessionCalls.push(tail)
          if (options.onChatSession) return options.onChatSession(tail)
          return Response.json({session: currentSession, driving: false, lineage: null})
        }
      }
      if (url.includes('/approvals?')) return Response.json({approvals: []})
      if (url.includes('/workflow-interactions')) return Response.json({items: [], next_cursor: null})
      if (url.endsWith('/providers')) {
        return Response.json({
          providers: [{provider_id: 'test', credential_status: 'available', models: [{model_id: 'offline'}]}],
        })
      }
      if (url.endsWith('/settings')) {
        const settings = {model: {provider_id: 'test', model_id: 'offline'}, generation: null, permission: 'manual'}
        const document = {settings, revision: 1}
        return Response.json({
          effective: settings,
          sources: {model: {scope: 'session'}},
          documents: {session: document, workspace: document, global: document},
          permission_presets: [{preset: 'manual', label: '手动', available: true}],
        })
      }
      if (url.includes('/content/')) {
        const rid = url.split('/content/').at(-1)
        return Response.json({content: `原文-${rid}`})
      }
      if (url.endsWith('/fork') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>
        if (options.onFork) return options.onFork(body)
      }
      return new Response(null, {status: 404})
    },
  })
  const store = new SyncStore({client, token: ''})
  const onSelectSession = options.onSelectSession ?? vi.fn()
  const onSessionMissing = options.onSessionMissing ?? vi.fn()
  const view = render(
    <ChatWorkspace
      client={client}
      store={store}
      workspaceId={workspace}
      cursor={0}
      selected={currentSession.session_id}
      onSelectSession={onSelectSession}
      onSessionMissing={onSessionMissing}
      onCreateSession={async () => {}}
      onSessionUpserted={() => {}}
      onSettings={() => {}}
      onWorkflowEdit={() => {}}
      onNavigate={() => {}}
    />,
  )
  return {
    ...view,
    chatSessionCalls: () => chatSessionCalls,
    rerenderSession: (next: SessionWire, nextItems: TimelineItem[] = []) => {
      currentSession = next
      currentItems = nextItems
      view.rerender(
        <ChatWorkspace
          client={client}
          store={store}
          workspaceId={workspace}
          cursor={0}
          selected={next.session_id}
          onSelectSession={onSelectSession}
          onSessionMissing={onSessionMissing}
          onCreateSession={async () => {}}
          onSessionUpserted={() => {}}
          onSettings={() => {}}
          onWorkflowEdit={() => {}}
          onNavigate={() => {}}
        />,
      )
    },
  }
}

it('fetches lineage for child sessions even when snapshot includes session, supports archived parent navigation, and falls back cleanly', async () => {
  const onSelectSession = vi.fn()
  const onSessionMissing = vi.fn()
  const archivedParentLineage: SessionLineageWire = {
    parent_session_id: 'ses_parent',
    parent_title: '主对话',
    parent_available: true,
    parent_archived: true,
    cut_record_id: 'rec_2',
    cut_position: 4,
    checkpoint_id: 'chk_1',
    turn_number: 2,
  }
  const view = mountSessionView({
    sessionOverride: {session_id: 'ses_child_archived_parent', parent_session_id: 'ses_parent'},
    onSelectSession,
    onSessionMissing,
    onChatSession: async sid => Response.json({
      session: {...session, session_id: sid, parent_session_id: sid === 'ses_child_unavail' ? 'ses_gone' : 'ses_parent'},
      driving: false,
      lineage: sid === 'ses_child_unavail'
        ? {
            parent_session_id: 'ses_gone',
            parent_title: '已删除父对话',
            parent_available: false,
            parent_archived: false,
            cut_record_id: 'rec_1',
            cut_position: 2,
            checkpoint_id: null,
            turn_number: 1,
          }
        : archivedParentLineage,
    }),
  })
  await waitFor(() => {
    expect(screen.getByRole('region', {name: '分叉来源'}).textContent).toContain('来自原对话「主对话」第 2 轮')
  })
  expect(view.chatSessionCalls()).toEqual(['ses_child_archived_parent'])
  fireEvent.click(screen.getByRole('button', {name: '查看原对话'}))
  expect(onSelectSession).toHaveBeenCalledWith(workspace, 'ses_parent')
  expect(onSessionMissing).not.toHaveBeenCalled()

  // Unavailable parent renders note without jump button.
  view.rerenderSession({...session, session_id: 'ses_child_unavail', parent_session_id: 'ses_gone'})
  await waitFor(() => expect(screen.getByRole('region', {name: '分叉来源'}).textContent).toContain('原对话不可用'))
  expect(screen.getByRole('region', {name: '分叉来源'}).textContent).toContain('来自原对话「已删除父对话」第 1 轮')
  expect(screen.queryByRole('button', {name: '查看原对话'})).toBeNull()

  // Failing lineage fetch keeps child session open with fallback hint and does not call onSessionMissing.
  cleanup()
  const missingSpy = vi.fn()
  const failView = mountSessionView({
    sessionOverride: {session_id: 'ses_child_fail', parent_session_id: 'ses_parent'},
    onSessionMissing: missingSpy,
    onChatSession: async () => new Response(null, {status: 500}),
  })
  await waitFor(() => expect(failView.chatSessionCalls()).toEqual(['ses_child_fail']))
  const fallbackBanner = await screen.findByRole('region', {name: '分叉来源'})
  expect(fallbackBanner.textContent).toContain('来自历史分叉对话')
  expect(missingSpy).not.toHaveBeenCalled()
})

it('discards late lineage responses after switching to another session', async () => {
  let resolveLate!: (res: Response) => void
  const latePromise = new Promise<Response>(resolve => { resolveLate = resolve })
  const view = mountSessionView({
    sessionOverride: {session_id: 'ses_child_slow', parent_session_id: 'ses_parent'},
    onChatSession: async sid => sid === 'ses_child_slow'
      ? latePromise
      : Response.json({session: {...session, session_id: sid, parent_session_id: null}, driving: false}),
  })
  await screen.findByRole('region', {name: '分叉来源'})
  view.rerenderSession({...session, session_id: 'ses_root_next', parent_session_id: null})
  await waitFor(() => expect(screen.queryByRole('region', {name: '分叉来源'})).toBeNull())

  await act(async () => {
    resolveLate(Response.json({
      session: {...session, session_id: 'ses_child_slow', parent_session_id: 'ses_parent'},
      driving: false,
      lineage: {
        parent_session_id: 'ses_parent',
        parent_title: '迟到父对话',
        parent_available: true,
        parent_archived: false,
        cut_record_id: 'rec_1',
        cut_position: 2,
        checkpoint_id: null,
        turn_number: 1,
      },
    }))
  })
  expect(screen.queryByRole('region', {name: '分叉来源'})).toBeNull()
  expect(screen.queryByText(/迟到父对话/)).toBeNull()
})

it('confirms empty-prefix behavior before editing the first user message and skips confirmation on later turns', async () => {
  const forkCalls: Record<string, unknown>[] = []
  const onSelectSession = vi.fn()
  const userItem = (id: string, order: number, text: string): TimelineItem => ({
    ...scope,
    item_id: id,
    kind: 'user_message',
    order_key: [order, 1, 1, id],
    revision: 1,
    source: {record_id: id},
    content: text,
    content_ref: null,
    actions: {edit_fork: {available: true, reason_code: null}},
  })
  mountSessionView({
    items: [
      userItem('u1', 1, '首条问题'),
      message('a1', 2, '首轮回答'),
      userItem('u2', 3, '第二条问题'),
      message('a2', 4, '第二轮回答'),
    ],
    onSelectSession,
    onFork: async body => {
      forkCalls.push(body)
      return Response.json({
        session: {
          ...session,
          session_id: body.edit_record_id === 'u1' ? 'ses_empty_child' : 'ses_turn1_child',
          parent_session_id: body.edit_record_id === 'u1' ? null : session.session_id,
        },
        empty_prefix: body.edit_record_id === 'u1',
      })
    },
  })

  const editButtons = await screen.findAllByRole('button', {name: '编辑到新对话'})
  expect(editButtons).toHaveLength(2)

  // First user message requires confirmation explaining empty conversation + workspace files kept.
  fireEvent.click(editButtons[0]!)
  const confirm = screen.getByRole('region', {name: '确认编辑首条消息'})
  expect(confirm.textContent).toContain('从空白对话开始，原文将放入草稿')
  expect(confirm.textContent).toContain('沿用当前项目文件')
  expect(forkCalls).toHaveLength(0)

  fireEvent.click(screen.getByRole('button', {name: '取消'}))
  expect(screen.queryByRole('region', {name: '确认编辑首条消息'})).toBeNull()
  expect(forkCalls).toHaveLength(0)

  fireEvent.click(editButtons[0]!)
  await act(async () => fireEvent.click(screen.getByRole('button', {name: '确认从空白对话开始'})))
  expect(forkCalls).toHaveLength(1)
  expect(forkCalls[0]).toMatchObject({edit_record_id: 'u1'})
  expect(onSelectSession).toHaveBeenCalledWith(workspace, 'ses_empty_child')

  // Second user message forks directly without the first-message empty-prefix confirmation.
  await act(async () => fireEvent.click(editButtons[1]!))
  expect(screen.queryByRole('region', {name: '确认编辑首条消息'})).toBeNull()
  expect(forkCalls).toHaveLength(2)
  expect(forkCalls[1]).toMatchObject({edit_record_id: 'u2'})
  expect(onSelectSession).toHaveBeenLastCalledWith(workspace, 'ses_turn1_child')
})
