import { describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../api/client'
import type { SessionWire } from '../api/types'
import { DEFAULT_VISIBLE_SESSIONS, MAX_CONCURRENT_DIRECTORY_REQUESTS, MAX_SESSION_WINDOW, SIDEBAR_COLLAPSED_KEY, SidebarStore, sortSessions } from './sidebar'

function session(id: string, overrides: Partial<SessionWire> = {}): SessionWire {
  return {
    session_id: id,
    lifecycle: 'active',
    health: 'ok',
    created_at: '2026-09-08T10:00:00Z',
    updated_at: '2026-09-08T10:00:00Z',
    current_task_run_id: null,
    parent_session_id: null,
    ...overrides,
  }
}

function fakeStorage() {
  const map = new Map<string, string>()
  return {
    getItem: (key: string) => map.get(key) ?? null,
    setItem: (key: string, value: string) => { map.set(key, value) },
  }
}

interface Route {
  pattern: RegExp
  reply: (url: string, call: number) => unknown
  status?: (call: number) => number
}

function routedFetch(routes: Route[]) {
  const calls = new Map<string, number>()
  const urls: string[] = []
  const fetchImpl: typeof fetch = async input => {
    const url = String(input)
    urls.push(url)
    const route = routes.find(candidate => candidate.pattern.test(url))
    if (route === undefined) {
      return new Response(JSON.stringify({error: {code: 'unrouted', message: url}}), {status: 404})
    }
    const call = (calls.get(route.pattern.source) ?? 0) + 1
    calls.set(route.pattern.source, call)
    return new Response(JSON.stringify(route.reply(url, call)), {status: route.status?.(call) ?? 200})
  }
  return {fetchImpl, urls}
}

const WORKSPACES = {
  items: [
    {workspace_id: 'ws_a', path: '/tmp/a', display_name: 'A', available: true, last_used_at: null, git_root: null},
    {workspace_id: 'ws_b', path: '/tmp/b', display_name: 'B', available: true, last_used_at: null, git_root: null},
  ],
  revision: 3,
}

function store(routes: Route[], storage: ReturnType<typeof fakeStorage> | null = fakeStorage()) {
  const {fetchImpl, urls} = routedFetch(routes)
  const instance = new SidebarStore(new ApiClient({baseUrl: '', token: '', fetchImpl}), {storage})
  return {store: instance, urls}
}

const sessionRoute = (sessions: SessionWire[], nextCursor: string | null = null): Route => ({
  pattern: /\/sessions\?/,
  reply: () => ({sessions, next_cursor: nextCursor}),
})

describe('sortSessions', () => {
  it('orders by pin, descending update time, and ascending session id', () => {
    const ordered = sortSessions([
      session('ses_z'),
      session('ses_a', {created_at: '2026-09-01T00:00:00Z'}),
      session('ses_new_pinned', {updated_at: '2026-09-01T00:00:00Z', metadata: {title: 'p', pinned: true, revision: 1}}),
      session('ses_recently_updated', {created_at: '2026-09-02T00:00:00Z', updated_at: '2026-09-10T00:00:00Z'}),
    ])
    expect(ordered.map(row => row.session_id)).toEqual(['ses_new_pinned', 'ses_recently_updated', 'ses_a', 'ses_z'])
  })
})

describe('SidebarStore', () => {
  it('retains registry changes across filters and excludes active upserts from archives', async () => {
    let release!: (value: typeof WORKSPACES) => void
    const registry = new Promise<typeof WORKSPACES>(resolve => {release=resolve})
    const instance = new SidebarStore({
      workspaces: vi.fn().mockResolvedValueOnce({...WORKSPACES,items:WORKSPACES.items.slice(0,1)}).mockReturnValue(registry),
      searchSessions: async () => ({sessions:[],next_cursor:null}),
    } as unknown as ApiClient, {storage:null})
    await instance.loadAll()
    const pending = instance.loadAll()
    instance.setArchived(true)
    release(WORKSPACES)
    await pending
    expect(instance.getState().workspaces).toHaveLength(2)
    instance.upsertSession('ws_a', session('ses_active'))
    expect(instance.getState().sessions.ws_a).toEqual([])
  })

  it('keeps search page order and uses the same order for a local insert', async () => {
    const {store: instance} = store([sessionRoute([
      session('ses_z', {created_at:'2026-09-01T00:00:00Z', updated_at:'2026-09-10T00:00:00Z'}),
      session('ses_a', {created_at:'2026-09-06T00:00:00Z'}),
    ], 'next')])
    await instance.refreshWorkspace('ws_a')
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toEqual(['ses_z', 'ses_a'])
    instance.upsertSession('ws_a', session('ses_b', {created_at:'2026-09-07T00:00:00Z'}))
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toEqual(['ses_z', 'ses_a', 'ses_b'])
    expect(instance.getState().nextCursor.ws_a).toBe('next')
  })

  it('retains missing directory fields and avoids re-reading a page for identical snapshots', async () => {
    const base = session('ses_a')
    const directory = {...base, metadata:{title:'目录标题', pinned:true, revision:2}, execution_status:'running' as const}
    const searchSessions = vi.fn(async (): Promise<{sessions: SessionWire[]; next_cursor: null}> => ({sessions:[directory], next_cursor:null}))
    const instance = new SidebarStore({searchSessions} as unknown as ApiClient, {storage:null})
    await instance.refreshWorkspace('ws_a')
    const initial = instance.getState().sessions.ws_a
    const refresh = instance.refreshWorkspace('ws_a')
    instance.upsertSession('ws_a', {...base, metadata:{...directory.metadata}})
    expect(instance.getState().sessions.ws_a).toBe(initial)
    instance.upsertSession('ws_a', {...base, execution_status:undefined})
    expect(instance.getState().sessions.ws_a[0]).toEqual(directory)
    await refresh
    expect(searchSessions).toHaveBeenCalledTimes(2)
    searchSessions.mockResolvedValueOnce({sessions:[{
      ...directory, execution_status:'idle',
      metadata:{title:'新目录标题', pinned:false, revision:3},
    }], next_cursor:null})
    await instance.refreshWorkspace('ws_a')
    expect(instance.getState().sessions.ws_a[0]).toMatchObject({
      execution_status:'idle', metadata:{title:'新目录标题', pinned:false, revision:3},
    })
  })

  it('keeps directory metadata when an archive response omits it', async () => {
    const base = session('ses_a')
    const archived = {...base, lifecycle:'archived' as const}
    const metadata = {title:'已有会话', pinned:true, revision:2}
    const instance = new SidebarStore({
      sessionLifecycle: async () => ({session:archived}),
    } as unknown as ApiClient, {storage:null})
    instance.setArchived(true)
    await instance.setArchivedSession('ws_a', {...base, metadata, execution_status:'idle'}, true)
    expect(instance.getState().sessions.ws_a).toEqual([{...archived, metadata, execution_status:'idle'}])
  })

  it('ignores delayed pagination after the filter changes', async () => {
    let resolve!: (value: { sessions: SessionWire[]; next_cursor: string | null }) => void
    const page = new Promise<{ sessions: SessionWire[]; next_cursor: string | null }>(done => { resolve = done })
    const search = vi.fn(async (_workspace: string, _search: string, archived: boolean, _cursor?: string, _include?: boolean, limit = 100) => {
      if (limit > 100) return page
      return { sessions: archived ? [session('ses_archived')] : [session('ses_active')], next_cursor: archived ? null : 'c2' }
    })
    const instance = new SidebarStore({
      workspaces: async () => ({ ...WORKSPACES, items: WORKSPACES.items.slice(0, 1) }), searchSessions: search,
    } as unknown as ApiClient, { storage: null })
    await instance.loadAll()
    const more = instance.loadMore('ws_a')
    instance.setArchived(true)
    await vi.waitFor(() => expect(instance.getState().sessions.ws_a[0].session_id).toBe('ses_archived'))
    resolve({ sessions: [session('ses_active_next')], next_cursor: 'c3' })
    await more
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toEqual(['ses_archived'])
    expect(instance.getState().nextCursor.ws_a).toBeNull()
  })

  it('ignores a delayed pagination failure from a previous filter', async () => {
    let reject!: (error: Error) => void
    const page = new Promise<never>((_done, fail) => { reject = fail })
    const instance = new SidebarStore({
      workspaces: async () => ({ ...WORKSPACES, items: WORKSPACES.items.slice(0, 1) }),
      searchSessions: async (_workspace: string, _query: string, archived: boolean, _cursor?: string, _include?: boolean, limit = 100) =>
        limit > 100 ? page : { sessions: [], next_cursor: archived ? null : 'c2' },
    } as unknown as ApiClient, { storage: null })
    await instance.loadAll()
    const more = instance.loadMore('ws_a')
    instance.setArchived(true)
    reject(new Error('old request failed'))
    await more
    expect(instance.getState().error).toBeNull()
  })

  it('coalesces invalidations during an in-flight directory read into one trailing read', async () => {
    const requests: Array<(page: {sessions: SessionWire[]; next_cursor: null}) => void> = []
    const instance = new SidebarStore({
      searchSessions: () => new Promise(resolve => {requests.push(resolve)}),
    } as unknown as ApiClient, {storage:null})
    const rows = (id: string) => ({sessions:[session(id)], next_cursor:null})
    const lead = instance.refreshWorkspace('ws_a')
    await Promise.resolve()
    expect(requests).toHaveLength(1)
    const follow = [instance.refreshWorkspace('ws_a'), instance.refreshWorkspace('ws_a')]
    expect(requests).toHaveLength(1)
    requests[0](rows('stale'))
    await vi.waitFor(() => expect(requests).toHaveLength(2))
    expect(instance.getState().sessions.ws_a).toBeUndefined()
    requests[1](rows('fresh'))
    await Promise.all([lead, ...follow])
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toEqual(['fresh'])
    expect(requests).toHaveLength(2)
  })

  it('ignores a delayed workspace refresh when the search generation changes', async () => {
    vi.useFakeTimers()
    try {
      let resolve!: (value: { sessions: SessionWire[]; next_cursor: string | null }) => void
      const page = new Promise<{ sessions: SessionWire[]; next_cursor: string | null }>(done => { resolve = done })
      let calls = 0
      const instance = new SidebarStore({
        workspaces: async () => ({ ...WORKSPACES, items: WORKSPACES.items.slice(0, 1) }),
        searchSessions: async (_workspace: string, query: string) => {
          if (++calls === 2) return page
          return { sessions: [session(query ? 'ses_match' : 'ses_old')], next_cursor: null }
        },
      } as unknown as ApiClient, { storage: null })
      await instance.loadAll()
      const refreshing = instance.refreshWorkspace('ws_a')
      instance.setSearch('match')
      await vi.advanceTimersByTimeAsync(300)
      expect(instance.getState().sessions.ws_a[0].session_id).toBe('ses_match')
      resolve({ sessions: [session('ses_old')], next_cursor: 'old_cursor' })
      await refreshing
      expect(instance.getState().sessions.ws_a[0].session_id).toBe('ses_match')
      expect(instance.getState().nextCursor.ws_a).toBeNull()
    } finally { vi.useRealTimers() }
  })

  it('re-reads the whole window when a local mutation overtakes it', async () => {
    let resolve!: (value: { sessions: SessionWire[]; next_cursor: string | null }) => void
    const page = new Promise<{ sessions: SessionWire[]; next_cursor: string | null }>(done => { resolve = done })
    let expanded = 0
    const first = session('ses_first')
    const inserted = session('ses_created')
    const next = session('ses_next')
    const instance = new SidebarStore({
      workspaces: async () => ({ ...WORKSPACES, items: WORKSPACES.items.slice(0, 1) }),
      searchSessions: async (_workspace: string, _query: string, _archived: boolean, _cursor?: string, _include?: boolean, limit = 100) =>
        limit === 100 ? {sessions: [first], next_cursor: '100'} : ++expanded === 1 ? page : {sessions: [first, inserted, next], next_cursor: null},
    } as unknown as ApiClient, { storage: null })
    await instance.loadAll()
    const more = instance.loadMore('ws_a')
    instance.upsertSession('ws_a', inserted)
    resolve({ sessions: [first, next], next_cursor: null })
    await more
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toEqual(['ses_first', 'ses_created', 'ses_next'])
  })

  it('refreshes loaded pages and removes old rows when the filter changes', async () => {
    let rows = [...Array.from({length: 100}, (_, index) => session(`ses_${index}`)), session('ses_old_tail')]
    const requests: {limit: number; cursor: string | undefined}[] = []
    const instance = new SidebarStore({
      workspaces: async () => ({...WORKSPACES, items: WORKSPACES.items.slice(0, 1)}),
      searchSessions: async (_workspace: string, _query: string, archived: boolean, cursor?: string, _include?: boolean, limit = 100) => {
        if (archived) throw new Error('archive lookup failed')
        requests.push({limit, cursor})
        return {sessions: rows.slice(0, limit), next_cursor: rows.length > limit ? String(limit) : null}
      },
    } as unknown as ApiClient, {storage: null})
    await instance.loadAll()
    for (let click = 0; click < 6; click += 1) await instance.loadMore('ws_a')
    expect(instance.getState().sessions.ws_a).toHaveLength(101)
    const pinned = session('ses_new_pinned', {metadata: {title:'Pinned', pinned:true, revision:1}})
    rows = [pinned, ...rows.slice(0, -1)]
    requests.length = 0
    await instance.refreshWorkspace('ws_a')
    const ids = instance.getState().sessions.ws_a.map(row => row.session_id)
    expect(ids).toHaveLength(101)
    expect(ids[0]).toBe('ses_new_pinned')
    expect(new Set(ids).size).toBe(101)
    expect(requests).toEqual([{limit: 125, cursor: undefined}])
    expect(ids).not.toContain('ses_old_tail')
    instance.setArchived(true)
    await vi.waitFor(() => expect(instance.getState().errors.ws_a).toBeTruthy())
    expect(instance.getState().sessions.ws_a ?? []).toEqual([])
    expect(instance.getState().staleWithError.ws_a).toBe(false)
  })

  it('can browse and refresh earlier windows of identically named sessions', async () => {
    const rows = Array.from({length: 1001}, (_, index) => session(`ses_${index}`, {
      metadata: {title:'新对话', pinned:false, revision:1},
    }))
    const cursors: (string | undefined)[] = []
    const digests: (string | undefined)[] = []
    const instance = new SidebarStore({
      workspaces: async () => ({...WORKSPACES, items: WORKSPACES.items.slice(0, 1)}),
      searchSessions: async (_ws: string, _query: string, archived: boolean, cursor?: string, _include?: boolean, limit = 100, options?: {includeOrderDigest?: boolean; expectedOrderDigest?: string}) => {
        cursors.push(cursor)
        digests.push(options?.expectedOrderDigest)
        const offset = Number(cursor ?? 0)
        const end = offset + limit
        return {
          sessions: archived ? [] : rows.slice(offset, end),
          next_cursor: !archived && end < rows.length ? String(end) : null,
          ...(options?.includeOrderDigest ? {order_digest: 'digest_1001'} : {}),
        }
      },
    } as unknown as ApiClient, {storage: null})
    await instance.loadAll()
    for (let click = 0; click < 60 && (instance.getState().visible.ws_a ?? 0) < 1000; click += 1) {
      await instance.loadMore('ws_a')
    }
    expect(instance.getState().sessions.ws_a).toHaveLength(1000)
    expect(instance.getState().nextCursor.ws_a).toBe('1000')
    await instance.moveWindow('ws_a', 'older')
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toEqual(['ses_1000'])
    expect(instance.getState().windowCursors.ws_a).toEqual(['1000'])
    expect(digests.at(-1)).toBe('digest_1001')
    await instance.refreshWorkspace('ws_a')
    expect(cursors.slice(-2)).toEqual(['1000', '1000'])
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toEqual(['ses_1000'])
    await instance.moveWindow('ws_a', 'newer')
    expect(instance.getState().sessions.ws_a).toHaveLength(1000)
    expect(instance.getState().windowCursors.ws_a).toEqual([])
  })

  it('loads every workspace first page and hides rows beyond the default reveal', async () => {
    const sessions = Array.from({length: 6}, (_, index) => session(`ses_${index}`))
    const {store: instance} = store([{
      pattern: /\/v1\/workspaces$/,
      reply: () => WORKSPACES,
    }, sessionRoute(sessions, 'c2')])
    await instance.loadAll()
    const state = instance.getState()
    expect(state.workspaces.map(row => row.workspace_id)).toEqual(['ws_a', 'ws_b'])
    expect(state.sessions.ws_a).toHaveLength(6)
    expect(state.visible.ws_a ?? DEFAULT_VISIBLE_SESSIONS).toBe(DEFAULT_VISIBLE_SESSIONS)
    expect(state.error).toBeNull()
  })

  it('keeps collapsed groups across instances and re-expands on demand', async () => {
    const storage = fakeStorage()
    const {store: first} = store([{pattern: /\/v1\/workspaces$/, reply: () => WORKSPACES}, sessionRoute([])], storage)
    await first.loadAll()
    first.toggleCollapsed('ws_a')
    expect(first.getState().collapsed.ws_a).toBe(true)
    expect(JSON.parse(storage.getItem(SIDEBAR_COLLAPSED_KEY) ?? '{}')).toEqual({ws_a: true})

    const {store: second} = store([{pattern: /\/v1\/workspaces$/, reply: () => WORKSPACES}, sessionRoute([])], storage)
    expect(second.getState().collapsed.ws_a).toBe(true)
    second.expandGroup('ws_a')
    expect(second.getState().collapsed.ws_a).toBe(false)
    expect(JSON.parse(storage.getItem(SIDEBAR_COLLAPSED_KEY) ?? '{}')).toEqual({ws_a: false})
  })

  it('does not fetch when closing an uncommitted or empty search', async () => {
    const {store: instance, urls} = store([{pattern:/\/v1\/workspaces$/, reply:() => WORKSPACES}, sessionRoute([])])
    await instance.loadAll()
    const loaded = urls.length
    instance.setSearchOpen(true)
    instance.setSearch('未提交')
    instance.setSearchOpen(false)
    expect(instance.getState().search).toBe('')
    expect(urls).toHaveLength(loaded)
  })

  it('clears old rows immediately when the filter changes', async () => {
    const old = session('old')
    const fresh = session('fresh')
    let complete!: (value: Response) => void
    const client = new ApiClient({baseUrl:'', token:'', fetchImpl: async input => {
      const url = String(input)
      if (url.endsWith('/workspaces')) return Response.json({...WORKSPACES, items:WORKSPACES.items.slice(0, 1)})
      if (url.includes('archived=true')) return new Promise(resolve => {complete = resolve})
      return Response.json({sessions:[old], next_cursor:null})
    }})
    const instance = new SidebarStore(client, {storage: null})
    await instance.loadAll()
    instance.setArchived(true)
    expect(instance.getState().sessions.ws_a).toBeUndefined()
    complete(Response.json({sessions:[fresh], next_cursor:null}))
    await vi.waitFor(() => expect(instance.getState().sessions.ws_a).toEqual([fresh]))
  })

  it('reveals already-loaded rows on 显示更多 before fetching the next page', async () => {
    const firstPage = Array.from({length: 6}, (_, index) => session(`ses_${index}`))
    const {store: instance, urls} = store([{
      pattern: /\/v1\/workspaces$/,
      reply: () => WORKSPACES,
    }, {
      pattern: /workspaces\/ws_a\/sessions\?/,
      reply: (_url, call) => call === 1
        ? {sessions: firstPage, next_cursor: 'c2'}
        : {sessions: [...firstPage, session('ses_6')], next_cursor: null},
    }])
    await instance.loadAll()
    const listLoads = urls.length
    await instance.loadMore('ws_a')
    expect(instance.getState().visible.ws_a).toBe(DEFAULT_VISIBLE_SESSIONS + 20)
    expect(instance.getState().sessions.ws_a).toHaveLength(6)
    expect(urls.length).toBe(listLoads) // local reveal only
    await instance.loadMore('ws_a')
    expect(instance.getState().sessions.ws_a.map(row => row.session_id)).toContain('ses_6')
    expect(instance.getState().nextCursor.ws_a).toBeNull()
  })

  it('retries session creation with the same command id after a failure', async () => {
    const created = session('ses_fresh')
    const bodies: string[] = []
    const fetchImpl: typeof fetch = async (input, init) => {
      const url = String(input)
      if (url.endsWith('/workspaces/ws_a/sessions') && init?.method === 'POST') {
        bodies.push(String(init.body))
        if (bodies.length === 1) return new Response(JSON.stringify({error: {code: 'x', message: 'boom'}}), {status: 500})
        return new Response(JSON.stringify({result: {session: created}}), {status: 200})
      }
      return new Response(JSON.stringify({items: [], revision: 1}), {status: 200})
    }
    const instance = new SidebarStore(new ApiClient({baseUrl: '', token: '', fetchImpl}), {storage: null})
    await expect(instance.createSession('ws_a')).rejects.toThrow('boom')
    await expect(instance.createSession('ws_a')).resolves.toEqual(created)
    expect(bodies).toHaveLength(2)
    expect(JSON.parse(bodies[0]).command_id).toBe(JSON.parse(bodies[1]).command_id)
    expect(instance.getState().sessions.ws_a?.map(row => row.session_id)).toContain('ses_fresh')
  })

  it('patches rename and pin in place without a refetch', async () => {
    const original = session('ses_t', {metadata: {title: '旧名', pinned: false, revision: 4}})
    const requests: Array<{method: string; url: string}> = []
    const fetchImpl: typeof fetch = async (input, init) => {
      requests.push({method: init?.method ?? 'GET', url: String(input)})
      if (init?.method === 'PATCH') {
        return new Response(JSON.stringify({metadata: {title: '新名', pinned: true, revision: 5}}), {status: 200})
      }
      return new Response(JSON.stringify({items: [], revision: 1}), {status: 200})
    }
    const instance = new SidebarStore(new ApiClient({baseUrl: '', token: '', fetchImpl}), {storage: null})
    instance.upsertSession('ws_a', original)
    await instance.renameSession('ws_a', original, '新名')
    await instance.togglePinned('ws_a', {...original, metadata: {title: '新名', pinned: false, revision: 5}})
    expect(requests.filter(row => row.method === 'PATCH')).toHaveLength(2)
    expect(requests.every(row => !row.url.includes('/sessions?'))).toBe(true)
  })

  it('drops a session row when archiving moves it outside the active filter', async () => {
    const original = session('ses_x')
    const lifecycle: typeof fetch = async (input, init) => {
      if (String(input).endsWith('/archive') && init?.method === 'POST') {
        return new Response(JSON.stringify({session: {...original, lifecycle: 'archived'}}), {status: 200})
      }
      return new Response(JSON.stringify({items: [], revision: 1}), {status: 200})
    }
    const instance = new SidebarStore(new ApiClient({baseUrl: '', token: '', fetchImpl: lifecycle}), {storage: null})
    instance.upsertSession('ws_a', original)
    await instance.setArchivedSession('ws_a', original, true)
    expect(instance.getState().sessions.ws_a).toHaveLength(0)
  })

  it('keeps previous rows and records an error when one workspace page fails to load', async () => {
    const kept = [session('ses_keep')]
    const {store: instance} = store([{
      pattern: /\/v1\/workspaces$/,
      reply: () => WORKSPACES,
    }, {
      pattern: /workspaces\/ws_a\/sessions\?/,
      reply: () => ({sessions: kept, next_cursor: null}),
      status: (call) => (call === 1 ? 200 : 500),
    }, {
      pattern: /workspaces\/ws_b\/sessions\?/,
      reply: () => ({sessions: [session('ses_b')], next_cursor: null}),
    }])
    await instance.loadAll()
    expect(instance.getState().sessions.ws_a?.map(row => row.session_id)).toEqual(['ses_keep'])
    expect(instance.getState().errors.ws_a).toBeUndefined()
    await instance.loadAll()
    const state = instance.getState()
    expect(state.sessions.ws_a?.map(row => row.session_id)).toEqual(['ses_keep'])
    expect(state.errors.ws_a).toBe('会话列表加载失败')
    expect(state.sessions.ws_b?.map(row => row.session_id)).toEqual(['ses_b'])
    expect(state.errors.ws_b).toBeUndefined()
  })

  it('debounces search input into one committed reload', async () => {
    vi.useFakeTimers()
    try {
      const {store: instance, urls} = store([{
        pattern: /\/v1\/workspaces$/,
        reply: () => WORKSPACES,
      }, sessionRoute([])])
      await instance.loadAll()
      const listLoads = urls.length
      instance.setSearchOpen(true)
      instance.setSearch('重')
      expect(instance.getState().committedSearch).toBe('')
      await vi.advanceTimersByTimeAsync(301)
      expect(instance.getState().committedSearch).toBe('重')
      const searched = urls.slice(listLoads).filter(url => url.includes('search=%E9%87%8D'))
      expect(searched.length).toBeGreaterThan(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('loads only the active expanded group among 50 workspaces on initial load and lazy-loads on expand', async () => {
    const storage = fakeStorage()
    const collapsed = Object.fromEntries(Array.from({length: 49}, (_, i) => [`ws_${i + 1}`, true]))
    storage.setItem(SIDEBAR_COLLAPSED_KEY, JSON.stringify(collapsed))
    const items = Array.from({length: 50}, (_, i) => ({
      workspace_id: `ws_${i}`, path: `/tmp/${i}`, display_name: `W${i}`, available: i !== 49, last_used_at: null, git_root: null,
    }))
    const requested: string[] = []
    const instance = new SidebarStore({
      workspaces: async () => ({items, revision: 1}),
      searchSessions: async (ws: string) => {
        requested.push(ws)
        return {sessions: [session(`${ws}_s1`)], next_cursor: null}
      },
    } as unknown as ApiClient, {storage})
    instance.setActiveWorkspace('ws_0')
    await instance.ensureLoaded()
    expect(requested).toEqual(['ws_0'])
    expect(instance.getState().groupStatus.ws_1).toBe('idle')
    expect(instance.getState().groupStatus.ws_49).toBe('unavailable')
    instance.toggleCollapsed('ws_1')
    await vi.waitFor(() => expect(instance.getState().groupStatus.ws_1).toBe('loaded'))
    expect(requested).toEqual(['ws_0', 'ws_1'])
  })

  it('does not block firstActiveSession on a slow non-current workspace', async () => {
    const instance = new SidebarStore({
      workspaces: async () => WORKSPACES,
      searchSessions: async (ws: string) => {
        if (ws === 'ws_b') return new Promise(() => {})
        return {sessions: [session('ses_active_fast')], next_cursor: null}
      },
    } as unknown as ApiClient, {storage: null})
    instance.setActiveWorkspace('ws_a')
    void instance.ensureLoaded()
    await expect(instance.firstActiveSession('ws_a')).resolves.toBe('ses_active_fast')
  })

  it('caps search fan-out concurrency at 4, prioritizes active workspace, and drops stale searches', async () => {
    vi.useFakeTimers()
    try {
      const storage = fakeStorage()
      storage.setItem(SIDEBAR_COLLAPSED_KEY, JSON.stringify({ws_2: true, ws_3: true, ws_4: true, ws_5: true}))
      const items = Array.from({length: 8}, (_, i) => ({
        workspace_id: `ws_${i}`, path: `/tmp/${i}`, display_name: `W${i}`, available: true, last_used_at: null, git_root: null,
      }))
      let inFlight = 0
      let maxInFlight = 0
      const order: string[] = []
      const pendingOld: Array<() => void> = []
      const instance = new SidebarStore({
        workspaces: async () => ({items, revision: 1}),
        searchSessions: async (ws: string, q: string) => {
          inFlight += 1
          maxInFlight = Math.max(maxInFlight, inFlight)
          if (q === 'first') {
            order.push(ws)
            return new Promise(resolve => {
              pendingOld.push(() => { inFlight -= 1; resolve({sessions: [session(`${ws}_stale`)], next_cursor: null}) })
            })
          }
          inFlight -= 1
          return {sessions: [session(`${ws}_${q || 'init'}`)], next_cursor: null}
        },
      } as unknown as ApiClient, {storage})
      instance.setActiveWorkspace('ws_7')
      await instance.ensureLoaded()
      expect(MAX_CONCURRENT_DIRECTORY_REQUESTS).toBe(4)

      instance.setSearch('first')
      await vi.advanceTimersByTimeAsync(300)
      expect(maxInFlight).toBeLessThanOrEqual(4)
      expect(order[0]).toBe('ws_7')
      expect(instance.getState().searchProgress?.total).toBe(8)

      instance.setSearch('second')
      await vi.advanceTimersByTimeAsync(300)
      pendingOld.forEach(done => done())
      await vi.waitFor(() => expect(instance.getState().searchProgress).toBeNull())
      for (const w of items) {
        expect(instance.getState().sessions[w.workspace_id]?.[0]?.session_id).toBe(`${w.workspace_id}_second`)
      }
    } finally {
      vi.useRealTimers()
    }
  })

  it('marks staleWithError on same-filter refresh error and preserves window on status-only refresh', async () => {
    let fail = false
    let status: 'idle' | 'running' = 'idle'
    const rows = Array.from({length: 8}, (_, i) => session(`ses_${i}`, {execution_status: status}))
    const instance = new SidebarStore({
      workspaces: async () => ({...WORKSPACES, items: WORKSPACES.items.slice(0, 1)}),
      searchSessions: async () => {
        if (fail) throw new Error('boom')
        return {sessions: rows.map(r => ({...r, execution_status: status})), next_cursor: null}
      },
    } as unknown as ApiClient, {storage: null})
    await instance.loadAll()
    await instance.loadMore('ws_a')
    expect(instance.getState().visible.ws_a).toBe(DEFAULT_VISIBLE_SESSIONS + 20)

    status = 'running'
    await instance.refreshWorkspace('ws_a')
    expect(instance.getState().sessions.ws_a[0].execution_status).toBe('running')
    expect(instance.getState().visible.ws_a).toBe(DEFAULT_VISIBLE_SESSIONS + 20)

    fail = true
    await instance.refreshWorkspace('ws_a')
    expect(instance.getState().staleWithError.ws_a).toBe(true)
    expect(instance.getState().sessions.ws_a).toHaveLength(8)
  })

  it('stops cross-window paging when pre-read detects order change and resets on 409 STALE', async () => {
    const firstWin = Array.from({length: MAX_SESSION_WINDOW}, (_, i) => session(`ses_${i}`))
    let reorderedBeforePage2 = true
    const cursors: (string | undefined)[] = []
    const instance = new SidebarStore({
      workspaces: async () => ({...WORKSPACES, items: WORKSPACES.items.slice(0, 1)}),
      searchSessions: async (_ws: string, _q: string, _arch: boolean, cursor?: string, _inc?: boolean, limit = 100, opts?: {includeOrderDigest?: boolean; expectedOrderDigest?: string}) => {
        cursors.push(cursor)
        if (opts?.expectedOrderDigest === 'd_valid') {
          throw Object.assign(new Error('stale'), {status: 409, code: 'stale'})
        }
        if (!cursor && opts?.includeOrderDigest && reorderedBeforePage2) {
          return {sessions: [session('ses_1000'), ...firstWin.slice(0, 999)], next_cursor: '1000', order_digest: 'd_new'}
        }
        if (!cursor && opts?.includeOrderDigest) {
          return {sessions: firstWin.slice(0, limit), next_cursor: '1000', order_digest: 'd_valid'}
        }
        return {sessions: firstWin.slice(0, limit), next_cursor: '1000'}
      },
    } as unknown as ApiClient, {storage: null})
    await instance.loadAll()
    for (let i = 0; i < 60 && (instance.getState().visible.ws_a ?? 0) < MAX_SESSION_WINDOW; i += 1) {
      await instance.loadMore('ws_a')
    }
    await instance.moveWindow('ws_a', 'older')
    expect(cursors.filter(c => c === '1000')).toHaveLength(0)
    expect(instance.getState().orderStale.ws_a).toBe(true)
    expect(instance.getState().sessions.ws_a[0].session_id).toBe('ses_1000')

    reorderedBeforePage2 = false
    await instance.refreshWorkspace('ws_a')
    await instance.moveWindow('ws_a', 'older')
    expect(instance.getState().orderStale.ws_a).toBe(true)
    expect(instance.getState().windowCursors.ws_a).toEqual([])
  })

  it('locates hidden active session, expands group, clears conflicting filters, and reveals target window', async () => {
    const storage = fakeStorage()
    storage.setItem(SIDEBAR_COLLAPSED_KEY, JSON.stringify({ws_b: true}))
    const instance = new SidebarStore({
      workspaces: async () => WORKSPACES,
      searchSessions: async (_ws: string, _q: string, archived: boolean, cursor?: string) => {
        if (archived) return {sessions: [], next_cursor: null}
        if (cursor === '1000') {
          return {
            sessions: Array.from({length: 10}, (_, i) => session(`ses_w2_${i}`)),
            next_cursor: null,
            order_digest: 'd_loc',
          }
        }
        return {sessions: [], next_cursor: null}
      },
      locateSession: async () => ({
        found: true,
        matches_filter: false,
        conflicting_filters: ['archived', 'search'],
        index: 1005,
        window_offset: 1000,
        window_index: 5,
        order_digest: 'd_loc',
        session: session('ses_w2_5'),
      }),
    } as unknown as ApiClient, {storage})
    instance.setArchived(true)
    instance.setSearch('missing')
    await instance.loadAll()
    const ok = await instance.locateCurrentSession('ws_b', 'ses_w2_5')
    expect(ok).toBe(true)
    const st = instance.getState()
    expect(st.collapsed.ws_b).toBe(false)
    expect(st.archived).toBe(false)
    expect(st.committedSearch).toBe('')
    expect(st.locateNotice).toContain('已清除冲突筛选')
    expect(st.locateNotice).toContain('仅看已归档')
    expect(st.locateNotice).toContain('搜索关键词')
    expect(st.windowCursors.ws_b).toEqual(['1000'])
    expect(st.visible.ws_b).toBeGreaterThanOrEqual(6)
    expect(st.sessions.ws_b.some(r => r.session_id === 'ses_w2_5')).toBe(true)
  })

  it('sends opt-in order_digest and locate query params via ApiClient', async () => {
    const requested: string[] = []
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        requested.push(String(input))
        return Response.json({ sessions: [], next_cursor: null })
      },
    })
    await client.searchSessions('ws_a', '', false, undefined, false, 100)
    await client.searchSessions('ws_a', 'abc', true, '1000', true, 1000, {
      includeOrderDigest: true,
      expectedOrderDigest: 'dig_1',
    })
    await client.locateSession('ws_a', 'ses_1', {
      search: 'abc',
      archived: true,
      includeExecution: true,
      windowSize: 1000,
    })
    expect(requested[0]).not.toContain('include_order_digest')
    expect(requested[0]).not.toContain('expected_order_digest')
    expect(requested[1]).toContain('include_order_digest=true')
    expect(requested[1]).toContain('expected_order_digest=dig_1')
    expect(requested[2]).toContain('/v1/workspaces/ws_a/sessions/ses_1/locate?')
    expect(requested[2]).toContain('window_size=1000')
  })
})
