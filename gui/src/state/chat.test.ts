import { describe, expect, it, vi } from 'vitest'
import { ChatStore, boundedItems, DraftStorage, SessionDraft, OutboxStorage, type ChatSocket } from './chat'
import { ApiClient, ApiError } from '../api/client'
import type { ChatSnapshot, StageFrame, TimelineItem } from '../api/chat'
const item = (n: number): TimelineItem => ({item_id:`i${n}`,kind:'assistant_message',workspace_id:'w',session_id:'s',order_key:[n,0,0,`i${n}`],source:{},revision:1,content:'hello',content_ref:null})
const snapshot = (sequence=0): ChatSnapshot => ({stream_epoch:'e',sequence,draft:null,timeline:{items:[item(1)],next_cursor:'old',has_more:true,bytes:0},queue:{revision:1,paused:false,active_agent_run_id:null,items:[]},event_cursor:0})
const stageFrame = (sequence:number, nodeRunId='nrun_1', stage='awaiting_model') => ({
  workspace_id:'w',session_id:'s',stream_epoch:'e',sequence,type:'stage',message_id:null,
  payload:{workflow_run_id:'wrun_1',node_run_id:nodeRunId,node_id:'gamma',stage,ts:'2026-01-01T00:00:00Z'},
})
function fixture(onSessionChanged?: () => void, scheduleReply?: (flush: () => void) => () => void) {
  const client = {chatSnapshot:vi.fn().mockResolvedValue(snapshot()),chatHistory:vi.fn(),chatWorkflows:vi.fn().mockResolvedValue({items:[],next_cursor:null}),chatSocketUrl:()=>'/stream'}
  const socket: ChatSocket = {onopen:null,onmessage:null,onclose:null,send:vi.fn(),close:vi.fn()}
  const store = new ChatStore(client as unknown as ApiClient,'w','s',()=>socket,onSessionChanged,scheduleReply)
  return {client,socket,store}
}
const tick = async () => {for(let i=0;i<10;i++)await Promise.resolve()}
describe('Chat synchronization',()=>{
  it('accepts server heartbeats and detects even one missed message', async () => {
    const {store, socket} = fixture()
    await store.start()
    const beat = (sequence: number) => socket.onmessage?.({data: JSON.stringify({type:'heartbeat',stream_epoch:'e',sequence})})
    beat(0)
    expect(store.getState().connection).toBe('live')
    beat(1)
    expect(store.getState().connection).toBe('reconnecting')
    store.stop()
  })
  it('invalidates the plan on cross-tab change and reconnect after a missed frame', async () => {
    vi.useFakeTimers()
    const changed = vi.fn()
    const {store, socket} = fixture(changed)
    try {
      await store.start()
      const initialHistory = store.getState().historyGeneration
      const notify = (sequence: number) => socket.onmessage?.({data:JSON.stringify({
        workspace_id:'w', session_id:'s', stream_epoch:'e', sequence, type:'queue_changed', payload:{},
      })})
      notify(1)
      notify(1)
      expect(changed).toHaveBeenCalledTimes(1)
      notify(3)
      await vi.runOnlyPendingTimersAsync()
      expect(changed).toHaveBeenCalledTimes(2)
      expect(store.getState().historyGeneration).toBeGreaterThan(initialHistory)
    } finally {store.stop(); vi.useRealTimers()}
  })
  it('requires a scoped stream hello after reconnecting at the same sequence', async () => {
    vi.useFakeTimers()
    const {store, socket} = fixture()
    try {
      await store.start()
      socket.onopen?.()
      expect(store.getState().connection).toBe('connecting')
      socket.onclose?.()
      await vi.runOnlyPendingTimersAsync()
      const hello = {workspace_id: 'w', session_id: 's', stream_epoch: 'e', sequence: 0, type: 'hello'}
      socket.onmessage?.({data: JSON.stringify({...hello, session_id: 'other'})})
      expect(store.getState().connection).toBe('reconnecting')
      socket.onmessage?.({data: JSON.stringify(hello)})
      expect(store.getState().connection).toBe('live')
    } finally {store.stop(); vi.useRealTimers()}
  })
  it('uses a finite retry budget when sockets close after open without a valid frame', async () => {
    vi.useFakeTimers()
    const {store, socket, client} = fixture()
    try {
      await store.start()
      for (let connection = 0; connection < 6; connection += 1) {
        socket.onopen?.()
        expect(store.getState().connection).not.toBe('live')
        socket.onclose?.()
        await vi.runOnlyPendingTimersAsync()
      }
      expect(store.getState().connection).toBe('offline')
      expect(client.chatSnapshot).toHaveBeenCalledTimes(6)
    } finally {store.stop(); vi.useRealTimers()}
  })
  it.each([401, 403, 404])('stops retrying when the session request returns %s', async status => {
    vi.useFakeTimers()
    const {store, client} = fixture()
    client.chatSnapshot.mockRejectedValue(new ApiError(status, 'unavailable', '无法访问会话'))
    try {
      await store.start()
      expect(store.getState()).toMatchObject({connection: 'offline', error: '无法访问会话'})
      expect(vi.getTimerCount()).toBe(0)
      expect(client.chatSnapshot).toHaveBeenCalledTimes(1)
    } finally {store.stop(); vi.useRealTimers()}
  })
  it('subscribes at snapshot watermark and deduplicates scoped deltas and durable replacement',async()=>{
    const {store,socket,client}=fixture();await store.start();socket.onopen?.()
    expect(socket.send).toHaveBeenCalledWith(JSON.stringify({type:'subscribe',stream_epoch:'e',after_sequence:0}))
    const frame={workspace_id:'w',session_id:'s',stream_epoch:'e',sequence:1,type:'reply_delta',message_id:'i2',payload:{text:'visible'}}
    socket.onmessage?.({data:JSON.stringify({...frame,session_id:'other'})});expect(store.getState().snapshot?.draft).toBeNull()
    socket.onmessage?.({data:JSON.stringify(frame)});socket.onmessage?.({data:JSON.stringify(frame)})
    expect(store.getState().snapshot?.draft?.text).toBe('visible')
    client.chatSnapshot.mockResolvedValue({...snapshot(2),timeline:{...snapshot().timeline,items:[item(1),item(2)]}})
    socket.onmessage?.({data:JSON.stringify({...frame,sequence:2,type:'reply_committed'})});await tick()
    expect(store.getState().items.map(i=>i.item_id)).toEqual(['i1','i2']);expect(store.getState().snapshot?.draft).toBeNull();store.stop()
  })
  it('drops late HTTP responses and releases listeners on a scope leaving',async()=>{
    const {store,client,socket}=fixture();let resolve!: (value:ChatSnapshot)=>void
    client.chatSnapshot.mockImplementation(()=>new Promise(r=>{resolve=r}))
    const start=store.start();store.stop();resolve(snapshot());await start
    expect(store.getState().snapshot).toBeNull();expect(socket.send).not.toHaveBeenCalled()
  })
  it('resyncs sequence gaps without replaying input',async()=>{
    vi.useFakeTimers();const {store,socket}=fixture();await store.start()
    socket.onmessage?.({data:JSON.stringify({workspace_id:'w',session_id:'s',stream_epoch:'e',sequence:9,type:'reply_delta'})})
    expect(store.getState().connection).toBe('reconnecting');expect(socket.close).toHaveBeenCalled();store.stop();vi.useRealTimers()
  })
  it('does not rewind deltas when a refresh response races streaming',async()=>{
    const {store,client,socket}=fixture();await store.start();let resolve!: (v:ChatSnapshot)=>void
    client.chatSnapshot.mockImplementation(()=>new Promise(r=>{resolve=r}));const pending=store.refresh()
    socket.onmessage?.({data:JSON.stringify({workspace_id:'w',session_id:'s',stream_epoch:'e',sequence:1,type:'reply_delta',message_id:'i2',payload:{text:'latest'}})})
    resolve(snapshot());await pending;expect(store.getState().snapshot?.draft?.text).toBe('latest');store.stop()
  })
  it('pages before cursor and bounds memory while retaining stable IDs',async()=>{
    const {store,client}=fixture();await store.start();client.chatHistory.mockResolvedValue({items:[item(0),item(1)],next_cursor:null})
    await store.older();expect(store.getState().items.map(i=>i.item_id)).toEqual(['i0','i1']);expect(store.getState().cursor).toBeNull();store.stop()
    const long=Array.from({length:10000},(_,i)=>item(i));expect(boundedItems(long)).toHaveLength(500);expect(boundedItems(long,true)[0].item_id).toBe('i0')
    expect(boundedItems(long.map(i=>({...i,content:'x'.repeat(20000)})))).toHaveLength(207)
  })
  it('updates node stages locally from stage frames without pulling history',async()=>{
    const {store,client,socket}=fixture();await store.start();socket.onopen?.()
    socket.onmessage?.({data:JSON.stringify(stageFrame(1))})
    socket.onmessage?.({data:JSON.stringify(stageFrame(2,'nrun_1','tool_preparing'))})
    socket.onmessage?.({data:JSON.stringify(stageFrame(3,'nrun_2','awaiting_model'))})
    expect(store.getState().snapshot?.stages?.map(s=>[s.node_run_id,s.stage])).toEqual([['nrun_1','tool_preparing'],['nrun_2','awaiting_model']])
    expect(client.chatSnapshot).toHaveBeenCalledTimes(1);store.stop()
  })
  it('protects streamed stages and draft from an older snapshot response',async()=>{
    const {store,client,socket}=fixture();await store.start()
    socket.onmessage?.({data:JSON.stringify(stageFrame(1,'nrun_1','tool_preparing'))})
    client.chatSnapshot.mockResolvedValue(snapshot())
    await store.refresh()
    expect(store.getState().snapshot?.sequence).toBe(1)
    expect(store.getState().snapshot?.stages?.[0]?.stage).toBe('tool_preparing')
    store.stop()
  })
  it('reconciles stages from the server snapshot on reconnect',async()=>{
    const {store,client}=fixture()
    const stages: StageFrame[] = [{workflow_run_id:'wrun_1',node_run_id:'nrun_9',node_id:'alpha',stage:'awaiting_model',ts:null}]
    client.chatSnapshot.mockResolvedValue({...snapshot(7),stages})
    await store.start()
    expect(store.getState().snapshot?.stages).toEqual(stages);store.stop()
  })
})
function scheduledReplies() {
  const callbacks = new Set<() => void>()
  const schedule = (paint: () => void) => {
    callbacks.add(paint)
    return () => { callbacks.delete(paint) }
  }
  const {store, client, socket} = fixture(undefined, schedule)
  const frame = (sequence: number, text = '', type = 'reply_delta', extra = {}) => socket.onmessage?.({
    data:JSON.stringify({
      workspace_id:'w', session_id:'s', stream_epoch:'e', sequence, type, message_id:'i2',
      payload:{text}, ...extra,
    }),
  })
  return {store, client, socket, frame, callbacks}
}

describe('live reply display scheduling', () => {
  it('publishes one update per frame for a burst of ordered Unicode deltas', async () => {
    const {store, frame, callbacks} = scheduledReplies()
    await store.start()
    frame(0, '', 'hello')
    const notify = vi.fn()
    const unsubscribe = store.subscribe(notify)
    try {
      frame(1, '字')
      expect(notify).not.toHaveBeenCalled()
      expect(store.getState().snapshot?.draft).toBeNull()
      frame(1, 'duplicate')
      frame(2, 'foreign', 'reply_delta', {session_id:'other'})
      frame(2, '\ud83d')
      frame(3, '\ude42最后')
      expect(notify).not.toHaveBeenCalled()
      expect(callbacks.size).toBe(1)
      expect(store.getState().snapshot?.sequence).toBe(0)
      callbacks.values().next().value!()
      expect(notify).toHaveBeenCalledTimes(1)
      expect(store.getState().snapshot?.sequence).toBe(3)
      expect(store.getState().snapshot?.draft?.text).toBe('字🙂最后')
      expect(callbacks.size).toBe(0)
    } finally {unsubscribe(); store.stop()}
  })

  it.each(['gap', 'overflow', 'disconnect'] as const)('flushes the accepted prefix on %s', async cause => {
    const {store, socket, frame, callbacks} = scheduledReplies()
    await store.start()
    frame(0, '', 'hello')
    const valid = cause === 'overflow' ? '🙂'.repeat(65536) : 'accepted'
    try {
      const prefix = valid.slice(0, -1)
      frame(1, prefix)
      frame(2, valid.slice(-1))
      expect(store.getState().snapshot?.draft).toBeNull()
      if (cause === 'gap') frame(4, 'skipped')
      if (cause === 'overflow') frame(3, '一')
      if (cause === 'disconnect') socket.onclose?.()
      expect(store.getState().connection).toBe('reconnecting')
      expect(store.getState().snapshot?.draft?.text).toBe(valid)
      expect(store.getState().snapshot?.sequence).toBe(2)
      expect(callbacks.size).toBe(0)
    } finally {store.stop()}
  })

  it.each([
    ['\ud83d', ['\ude42'], 4],
    ['\ud83d', ['', '\ude42'], 4],
    ['\ud83d', ['字'], 6],
    ['\ude42', ['\ud83d'], 6],
  ] as const)('counts UTF-8 across streamed and restored draft boundaries (%j, %j)', async (first, deltas, bytes) => {
    const {store, client, frame, callbacks} = scheduledReplies()
    const prefix = 'x'.repeat(262144 - bytes) + first
    client.chatSnapshot.mockResolvedValue({...snapshot(), draft:{message_id:'i2', text:prefix, revision:1}})
    await store.start()
    frame(0, '', 'hello')
    try {
      deltas.forEach((chunk, index) => frame(index + 1, chunk))
      callbacks.values().next().value!()
      const text = prefix + deltas.join('')
      expect(new TextEncoder().encode(text)).toHaveLength(262144)
      expect(store.getState().snapshot?.draft?.text).toBe(text)
      frame(deltas.length + 1, 'x')
      expect(store.getState().connection).toBe('reconnecting')
      expect(store.getState().snapshot?.draft?.text).toBe(text)
    } finally {store.stop()}
  })

  it('flushes the final live text before HTTP commit and discards a stopped reply', async () => {
    const {store, client, frame, callbacks} = scheduledReplies()
    await store.start()
    frame(1, '开头')
    frame(2, '结尾')
    client.chatSnapshot.mockResolvedValue({
      ...snapshot(3), timeline:{...snapshot().timeline, items:[item(1), {...item(2), content:'开头结尾'}]},
    })
    frame(3, '', 'reply_committed')
    expect(store.getState().snapshot?.draft?.text).toBe('开头结尾')
    expect(callbacks.size).toBe(0)
    await tick()
    expect(store.getState().snapshot?.draft).toBeNull()
    expect(store.getState().items.at(-1)?.content).toBe('开头结尾')
    frame(4, '应停止', 'reply_delta', {message_id:'i3'})
    client.chatSnapshot.mockResolvedValue(snapshot(5))
    frame(5, '', 'run_state', {payload:{discard_message_id:'i3'}})
    expect(store.getState().snapshot?.draft).toBeNull()
    expect(callbacks.size).toBe(0)
    await tick()
    store.stop()
  })

  it('preserves a pending watermark through an older refresh and cancels the old scope on stop', async () => {
    const {store, client, frame, callbacks} = scheduledReplies()
    await store.start()
    frame(1, '旧会话')
    frame(2, '刷新前')
    await store.refresh()
    expect(store.getState().snapshot?.draft?.text).toBe('旧会话刷新前')
    expect(callbacks.size).toBe(0)
    frame(3, '离开前')
    frame(4, '最后')
    const oldPaint = callbacks.values().next().value!
    const notify = vi.fn()
    const unsubscribe = store.subscribe(notify)
    store.stop()
    expect(notify).not.toHaveBeenCalled()
    unsubscribe()
    expect(store.getState().snapshot?.draft?.text).toBe('旧会话刷新前离开前最后')
    expect(callbacks.size).toBe(0)
    client.chatSnapshot.mockResolvedValue(snapshot())
    await store.start()
    frame(1, '新流')
    frame(2, '第二帧')
    oldPaint()
    expect(store.getState().snapshot?.draft).toBeNull()
    callbacks.values().next().value!()
    expect(store.getState().snapshot?.draft?.text).toBe('新流第二帧')
    store.stop()
  })
})

function storage() {const values=new Map<string,string>();return {getItem:(key:string)=>values.get(key)??null,setItem:(key:string,value:string)=>{values.set(key,value)},removeItem:(key:string)=>{values.delete(key)}}}
describe('draft and outbox retention',()=>{
  it('keeps 20 scoped drafts, refuses silent eviction and offers explicit clearing',()=>{
    const drafts=new DraftStorage(storage());for(let i=0;i<20;i++)drafts.write('w',`s${i}`,'中文草稿')
    expect(()=>drafts.write('other','s0','new')).toThrow('20');expect(drafts.read('w','s0')).toBe('中文草稿')
    drafts.remove(drafts.key('w','s0'));drafts.write('other','s0','new');expect(drafts.read('other','s0')).toBe('new')
    expect(()=>drafts.write('other','s0','x'.repeat(4097))).toThrow('4096')
  })
  it('clears matching unsaved text and accepted follow-ups without evicting another draft', () => {
    const drafts = new DraftStorage(storage())
    for (let i=0; i<20; i++) drafts.write('w', 's'+i, '保留')
    const draft = new SessionDraft(drafts, 'w', 'extra')
    draft.setText('发送')
    expect(draft.getError()).toBeTruthy()
    draft.markSent({client_message_id:'first', intent:'send', text:'发送'})
    expect(draft.clearSent({client_message_id:'first', intent:'send', text:'发送'})).toBe(true)
    expect(draft.getError()).toBeNull()
    expect(draft.getText()).toBe('')
    expect(Object.keys(drafts.entries())).toHaveLength(20)
    const follow = new SessionDraft(drafts, 'w', 's1')
    follow.setWorkflow({label:'流程', reference:{workflow_definition_id:'w',workflow_revision_id:'v'}})
    follow.markSent({client_message_id:'second', intent:'steer', text:'保留'})
    expect(follow.clearSent({client_message_id:'second', intent:'steer', text:'保留'})).toBe(true)
    expect(drafts.read('w','s1')).toBe('')
  })
  it('retains immutable id and intent through reload until explicitly reconciled',()=>{
    const memory=storage();const outbox=new OutboxStorage(memory);const input={client_message_id:'same',text:'hello',intent:'follow_up' as const,target_agent_run_id:'r'}
    outbox.write('w','a',input);expect(new OutboxStorage(memory).read('w','a')).toEqual(input);expect(outbox.read('w','b')).toBeNull()
    outbox.write('w','a',null);expect(outbox.read('w','a')).toBeNull()
  })
})

describe('history recovery boundaries',()=>{
  it('keeps a gap when a smaller older page fits after a byte trim', async () => {
    const {store,client}=fixture()
    const big = (n:number) => ({...item(n), content:'x'.repeat(1500000)})
    client.chatSnapshot.mockResolvedValue({...snapshot(),timeline:{items:[big(3),big(4)],next_cursor:'older'}})
    await store.start()
    client.chatHistory.mockResolvedValueOnce({items:[big(2)],next_cursor:'first'})
    await store.older()
    expect(store.missingLatest).toBe(true)
    client.chatHistory.mockResolvedValueOnce({items:[item(1)],next_cursor:null})
    await store.older()
    expect(store.missingLatest).toBe(true)
    await store.refresh()
    expect(store.getState().items.map(row => row.item_id)).toEqual(['i1','i2','i3'])
    store.stop()
  })
  it('keeps trimmed live history reachable after the oldest cursor was exhausted',async()=>{
    const {store,client}=fixture()
    client.chatSnapshot.mockResolvedValue({...snapshot(),timeline:{items:[item(1)],next_cursor:null,has_more:false,bytes:0}})
    await store.start()
    for(let n=2;n<=501;n++) {
      client.chatSnapshot.mockResolvedValue({...snapshot(n),timeline:{items:[item(n)],next_cursor:`before${n}`,has_more:true,bytes:0}})
      await store.refresh()
    }
    expect(store.getState().items).toHaveLength(500)
    expect(store.missingLatest).toBe(false)
    expect(store.getState().trimmed).toBe(true)
    expect(store.getState().cursor).not.toBeNull()
    client.chatHistory.mockResolvedValue({items:[item(1)],next_cursor:null})
    await store.older()
    expect(store.getState().items[0].item_id).toBe('i1')
    store.stop()
  })
  it('restarts from a contiguous snapshot after more than one page arrived offline',async()=>{
    const {store,client}=fixture();await store.start()
    client.chatSnapshot.mockResolvedValue({...snapshot(120),timeline:{items:Array.from({length:50},(_,i)=>item(i+71)),next_cursor:'before71',has_more:true,bytes:0}})
    await store.start()
    expect(store.getState().items[0].item_id).toBe('i71')
    expect(store.getState().cursor).toBe('before71')
    client.chatHistory.mockResolvedValue({items:Array.from({length:50},(_,i)=>item(i+21)),next_cursor:'before21'})
    await store.older()
    expect(client.chatHistory).toHaveBeenCalledWith('w','s','before71')
    expect(store.getState().items).toHaveLength(100)
    store.stop()
  })
  it('releases history loading when a reconnect invalidates an in-flight page',async()=>{
    const {store,client}=fixture();await store.start()
    let resolve!: (value:unknown)=>void
    client.chatHistory.mockImplementation(()=>new Promise(r=>{resolve=r}))
    const older=store.older();expect(store.getState().loadingHistory).toBe(true)
    await store.start();resolve({items:[item(0)],next_cursor:null});await older
    expect(store.getState().loadingHistory).toBe(false)
    expect(store.getState().cursor).toBe('old')
    store.stop()
  })
})

describe('unified history retention (P10.4)',()=>{
  it('bounds mixed user/assistant/fact records by count and bytes while keeping the newest tail',()=>{
    const mixed: TimelineItem[] = Array.from({length: 600},(_,i)=>i%3===0
      ? {...item(i),kind:'user_message' as const,source:{turn_id:`t${i}`}}
      : i%3===1
        ? {...item(i),kind:'tool_activity' as const,content:{tool_name:'read',status:'succeeded'}}
        : item(i))
    const bounded = boundedItems(mixed)
    expect(bounded).toHaveLength(500)
    expect(bounded.at(-1)?.item_id).toBe('i599')
    expect(bounded.some(i=>i.kind==='tool_activity')).toBe(true)
    // Byte cap: 4 MiB ceiling holds even with heavy contents.
    const heavy = boundedItems(mixed.map(i=>({...i,content:'x'.repeat(20000)})))
    const bytesOf = (items: TimelineItem[]) => items.reduce((n,i)=>n+new TextEncoder().encode(JSON.stringify(i)).length,0)
    expect(bytesOf(heavy)).toBeLessThanOrEqual(4*1024*1024)
    expect(heavy.at(-1)?.item_id).toBe('i599')
  })
  it('keeps durable history reachable when a new epoch replaces the client window',async()=>{
    vi.useFakeTimers()
    const {store,client}=fixture();await store.start()
    // Core restart: a new stream epoch serves a fresh snapshot window.
    client.chatSnapshot.mockResolvedValue({...snapshot(5),stream_epoch:'epoch-2',timeline:{items:[item(501)],next_cursor:'before501',has_more:true,bytes:0}})
    await store.start()
    expect(store.getState().snapshot?.stream_epoch).toBe('epoch-2')
    expect(store.getState().items.map(i=>i.item_id)).toEqual(['i501'])
    // The durable past is not gone: the cursor still pages it back.
    client.chatHistory.mockResolvedValue({items:[item(500)],next_cursor:'before500'})
    await store.older()
    expect(store.getState().items.map(i=>i.item_id)).toEqual(['i500','i501'])
    store.stop();vi.useRealTimers()
  })
})

describe('Workflow card history', () => {
  const positions = (first: number, last: number) =>
    Array.from({length: first - last + 1}, (_, index) => first - index)
  const card = (position: number) => ({
    client_message_id: `card-${position}`, position, text: `Workflow ${position}`,
    status: 'settled', run_status: 'completed', workflow_run_id: null, task_run_id: null, outcome: null,
    workflow: {workflow_definition_id: 'pipeline', workflow_revision_id: 'rev'},
  })

  it('refreshes only the head and pages with active cards, and reconciles after a missed event', async () => {
    vi.useFakeTimers()
    const {store, client, socket} = fixture()
    const status = new Map<number, string>([[480, 'running'], [380, 'running']])
    client.chatWorkflows.mockImplementation(async (_workspace, _session, before?: string) => {
      const from = before === undefined ? 550 : Number(before) - 1
      return {
        items: positions(from, Math.max(from - 49, 1)).map(position => ({
          ...card(position), run_status: status.get(position) ?? 'completed',
        })),
        next_cursor: from > 50 ? String(from - 49) : null,
      }
    })
    const notify = (sequence: number, type = 'queue_changed') => socket.onmessage?.({data: JSON.stringify({
      workspace_id: 'w', session_id: 's', stream_epoch: 'e', sequence, type, payload: {},
    })})
    const cardRequests = () => client.chatWorkflows.mock.calls.map(([, , before]) => before)
    const cardStatus = (position: number) =>
      store.getState().workflowCards.find(item => item.position === position)?.run_status
    try {
      await store.start()
      notify(0, 'hello')
      await tick()
      for (let page = 0; page < 9; page++) await store.olderCards()
      client.chatWorkflows.mockClear()
      client.chatSnapshot.mockClear()

      await vi.advanceTimersByTimeAsync(60_000)
      expect(cardRequests()).toEqual([])
      expect(client.chatSnapshot).not.toHaveBeenCalled()
      status.set(480, 'completed')
      notify(1)
      await tick()
      expect(cardRequests()).toEqual([undefined, '501', '401'])
      expect(cardStatus(480)).toBe('completed')

      client.chatWorkflows.mockClear()
      status.set(380, 'completed')
      await vi.advanceTimersByTimeAsync(30_000)
      expect(cardRequests()).toEqual([undefined, '401'])
      expect(cardStatus(380)).toBe('completed')

      client.chatWorkflows.mockClear()
      notify(2)
      await tick()
      expect(cardRequests()).toEqual([undefined])
    } finally {store.stop(); vi.useRealTimers()}
  })

  it('reloads active cards displaced from the head after older cards were loaded', async () => {
    const {store, client, socket} = fixture()
    let head = 100
    let status = 'running'
    client.chatWorkflows.mockImplementation(async (_workspace, _session, before?: string) => {
      const from = before === undefined ? head : Number(before) - 1
      return {
        items: positions(from, Math.max(from - 49, 1)).map(position => ({
          ...card(position), run_status: position === 55 ? status : 'completed',
        })),
        next_cursor: from > 50 ? String(from - 49) : null,
      }
    })
    try {
      await store.start()
      await tick()
      await store.olderCards()
      client.chatWorkflows.mockClear()
      head = 110
      status = 'completed'
      socket.onmessage?.({data: JSON.stringify({
        workspace_id: 'w', session_id: 's', stream_epoch: 'e',
        sequence: 1, type: 'queue_changed', payload: {},
      })})
      await tick()
      const cards = store.getState().workflowCards
      expect(cards.map(item => item.position)).toEqual(positions(110, 1))
      expect(cards.find(item => item.position === 55)?.run_status).toBe('completed')
      expect(client.chatWorkflows.mock.calls.map(([, , before]) => before)).toEqual([undefined, '56'])
    } finally {store.stop()}
  })

  it.each([499, 500, 501, 550])('keeps a contiguous current and older window with %i cards', async count => {
    const {store, client, socket} = fixture()
    let head = count
    client.chatWorkflows.mockImplementation(async (_workspace, _session, before?: string) => {
      const from = before === undefined ? head : Number(before) - 1
      return {items: positions(from, Math.max(from - 49, 1)).map(card),
        next_cursor: from > 50 ? String(from - 49) : null}
    })
    const shown = () => store.getState().workflowCards.map(item => item.position)
    try {
      await store.start()
      await tick()
      for (let page = 0; page < 9; page++) await store.olderCards()
      expect(shown()).toEqual(positions(count, Math.max(count - 499, 1)))
      head++
      socket.onmessage?.({data:JSON.stringify({
        workspace_id:'w', session_id:'s', stream_epoch:'e', sequence:1, type:'queue_changed', payload:{},
      })})
      await tick()
      expect(shown()).toEqual(positions(head, Math.max(head - 499, 1)))
      expect(store.getState().cardsCursor).toBe(head > 500 ? String(head - 499) : null)
      if (head > 500) {
        await store.olderCards()
        expect(shown()).toEqual(positions(head - 500, Math.max(head - 549, 1)))
        expect(store.getState().browsingCardHistory).toBe(true)
        await store.latestCards()
        expect(shown()).toEqual(positions(head, head - 49))
        expect(store.getState().browsingCardHistory).toBe(false)
      }
    } finally {store.stop()}
  })
})

it('starts paging from the new tail after missing an entire window', async () => {
  const {store,client} = fixture()
  await store.start()
  client.chatSnapshot.mockResolvedValue({...snapshot(70),timeline:{
    items:[item(66),item(67)], next_cursor:'before66', has_more:true, bytes:0,
  }})
  await store.refresh()
  expect(store.getState().cursor).toBe('before66')
  client.chatHistory.mockResolvedValue({items:[item(65)],next_cursor:'more'})
  await store.older()
  expect(store.getState().items.map(row=>row.item_id)).toEqual(['i65','i66','i67'])
  store.stop()
})

it('preserves retyped identical text across a remount and a late receipt', () => {
  const drafts = new DraftStorage(storage())
  const draft = new SessionDraft(drafts,'w','s')
  const input = {client_message_id:'first',intent:'send' as const,text:'same'}
  draft.setText(input.text)
  draft.markSent(input)
  draft.setText('')
  draft.setText(input.text)
  expect(new SessionDraft(drafts,'w','s').clearSent(input)).toBe(false)
  expect(drafts.read('w','s')).toBe('same')
})
