import { commandId } from '../views/lib/editor'
import { ApiError, type ApiClient, type LocateSessionResponse, type WorkspaceEntry, type WorkspaceList } from '../api/client'
import type { SessionMetadata, SessionWire } from '../api/types'
import { createBrowserSafeStorage } from './storage'

/**
 * Cross-workspace sidebar data, owned at the App level.
 * Switching a workspace remounts `ActiveWorkspace`, so directory data and
 * collapse state live here and survive workspace remounts.
 */

export const SIDEBAR_COLLAPSED_KEY = 'morrow.sidebar.collapsed.v1'
export const DEFAULT_VISIBLE_SESSIONS = 5
export const MAX_CONCURRENT_DIRECTORY_REQUESTS = 4
const REVEAL_STEP = 20
const SESSION_PAGE_SIZE = 100
export const MAX_SESSION_WINDOW = 1000

export type SidebarGroupStatus = 'idle' | 'loading' | 'loaded' | 'error' | 'unavailable'

export interface SidebarState {
  revision: number
  workspaces: WorkspaceEntry[]
  workspacesLoaded: boolean
  workspacesRevision: number
  sessions: Record<string, SessionWire[]>
  nextCursor: Record<string, string | null>
  windowCursors: Record<string, string[]>
  errors: Record<string, string>
  visible: Record<string, number>
  collapsed: Record<string, boolean>
  searchOpen: boolean
  search: string
  committedSearch: string
  archived: boolean
  includeExecution: boolean
  loading: boolean
  loadingMore: Record<string, boolean>
  error: string | null
  activeWorkspaceId: string | null
  groupStatus: Record<string, SidebarGroupStatus>
  loadedFilterKey: Record<string, string>
  staleWithError: Record<string, boolean>
  orderDigest: Record<string, string | null>
  orderStale: Record<string, boolean>
  searchProgress: { completed: number; total: number } | null
  locateNotice: string | null
  locateError: string | null
}

const emptyMaps = () => ({
  sessions: {},
  nextCursor: {},
  windowCursors: {},
  errors: {},
  visible: {},
  loadedFilterKey: {},
  staleWithError: {},
  orderDigest: {},
  orderStale: {},
  loadingMore: {},
  searchProgress: null,
  locateNotice: null,
  locateError: null,
})

export function createInitialSidebarState(collapsed: Record<string, boolean> = {}): SidebarState {
  return {
    revision: 0,
    workspaces: [],
    workspacesLoaded: false,
    workspacesRevision: 0,
    collapsed,
    searchOpen: false,
    search: '',
    committedSearch: '',
    archived: false,
    includeExecution: false,
    loading: false,
    error: null,
    activeWorkspaceId: null,
    groupStatus: {},
    ...emptyMaps(),
  }
}

export function sortSessions(sessions: SessionWire[]): SessionWire[] {
  return [...sessions].sort((a, b) =>
    Number(b.metadata?.pinned ?? false) - Number(a.metadata?.pinned ?? false) ||
    Date.parse(b.updated_at) - Date.parse(a.updated_at) ||
    (a.session_id < b.session_id ? -1 : Number(a.session_id > b.session_id)),
  )
}

function mergeSession(prev: SessionWire, inc: SessionWire): SessionWire {
  const before = prev.metadata
  const after = inc.metadata
  const metadata = after === undefined || (before !== undefined && (
    after.revision < before.revision ||
    after.revision === before.revision && after.title === before.title && after.pinned === before.pinned
  )) ? before : after
  const merged = {
    ...prev,
    ...inc,
    metadata,
    execution_status: inc.execution_status === undefined ? prev.execution_status : inc.execution_status,
  }
  return (Object.keys(merged) as Array<keyof SessionWire>).every(k => Object.is(merged[k], prev[k])) ? prev : merged
}

function mergeSessions(current: SessionWire[], inc: SessionWire): SessionWire[] {
  const prev = current.find(r => r.session_id === inc.session_id)
  const upd = prev ? mergeSession(prev, inc) : inc
  return upd === prev ? current : sortSessions(prev ? current.map(r => r === prev ? upd : r) : [...current, upd])
}

const withKey = <T>(m: Record<string, T>, k: string, v: T): Record<string, T> => ({ ...m, [k]: v })

function isOrderStaleError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status === 409 || error.code === 'stale' || error.details?.reason === 'directory_order_changed'
  }
  const o = error && typeof error === 'object' ? (error as { status?: unknown; code?: unknown }) : null
  return o?.status === 409 || o?.code === 'stale'
}

function readCollapsed(storage: Pick<Storage, 'getItem'> | null): Record<string, boolean> {
  if (!storage) return {}
  try {
    const v: unknown = JSON.parse(storage.getItem(SIDEBAR_COLLAPSED_KEY) ?? '{}')
    if (!v || typeof v !== 'object' || Array.isArray(v)) return {}
    return Object.fromEntries(Object.entries(v).filter(([, f]) => typeof f === 'boolean'))
  } catch { return {} }
}

export interface SidebarStoreOptions {
  storage?: Pick<Storage, 'getItem' | 'setItem'> | null
  debounceMs?: number
}

type WindowMove = { generation: number; done: Promise<void> }
type DirectoryRefresh = { generation: number; again: boolean; minSize: number; reset: boolean; done: Promise<boolean> }
type ReadWindowOpts = { includeOrderDigest?: boolean; expectedOrderDigest?: string; keepOrderStale?: boolean }

export class SidebarStore {
  readonly client: ApiClient
  private state: SidebarState
  private listeners = new Set<() => void>()
  private generation = 0
  private registryTicket = 0
  private resetWindows = new Set<string>()
  private workspaceRequests = new Map<string, number>()
  private workspaceListLoad: Promise<WorkspaceList> | null = null
  private directoryLoad: Promise<void> | null = null
  private directoryBatchReady: Promise<void> | null = null
  private directoryBootstrapped = false
  private windowMoves = new Map<string, WindowMove>()
  private refreshes = new Map<string, DirectoryRefresh>()
  private createKeys = new Map<string, string>()
  private searchTimer: ReturnType<typeof setTimeout> | null = null
  private readonly storage: Pick<Storage, 'getItem' | 'setItem'> | null
  private readonly debounceMs: number

  constructor(client: ApiClient, options: SidebarStoreOptions = {}) {
    this.client = client
    this.storage = options.storage !== undefined ? options.storage : createBrowserSafeStorage('local')
    this.debounceMs = options.debounceMs ?? 300
    this.state = createInitialSidebarState(readCollapsed(this.storage))
  }

  getState = () => this.state
  subscribe = (listener: () => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }
  private patch(value: Partial<SidebarState>) {
    this.state = { ...this.state, ...value, revision: this.state.revision + 1 }
    this.listeners.forEach(fn => fn())
  }

  private filterKey(): string {
    const s = this.state
    return `${s.committedSearch}|${s.archived}|${s.includeExecution}`
  }

  private hasFilter(): boolean {
    const s = this.state
    return s.committedSearch !== '' || s.archived || s.includeExecution
  }

  private isTarget(w: WorkspaceEntry): boolean {
    const s = this.state
    return w.available && (this.hasFilter() || !s.collapsed[w.workspace_id] || w.workspace_id === s.activeWorkspaceId)
  }

  private statusMap(items = this.state.workspaces): Record<string, SidebarGroupStatus> {
    const out: Record<string, SidebarGroupStatus> = {}
    for (const w of items) out[w.workspace_id] = w.available ? 'idle' : 'unavailable'
    return out
  }

  private async runBatch(rawIds: string[], gen: number, reset: boolean, trackProgress: boolean): Promise<void> {
    const { activeWorkspaceId: active, collapsed } = this.state
    const rank = (id: string) => (id === active ? 0 : !collapsed[id] ? 1 : 2)
    const ordered = [...rawIds].sort((a, b) => rank(a) - rank(b))
    const total = ordered.length
    if (trackProgress && total > 0 && gen === this.generation) {
      this.patch({ searchProgress: { completed: 0, total } })
    }
    let nextIdx = 0
    let completed = 0
    const worker = async () => {
      while (gen === this.generation) {
        const i = nextIdx++
        if (i >= total) break
        try { await this.requestWorkspace(ordered[i]!, 0, reset) } catch { /* surfaced */ }
        completed += 1
        if (trackProgress && gen === this.generation) this.patch({ searchProgress: { completed, total } })
      }
    }
    await Promise.allSettled(Array.from({ length: Math.min(MAX_CONCURRENT_DIRECTORY_REQUESTS, total) }, worker))
    if (gen === this.generation) this.patch({ loading: false, searchProgress: null })
  }

  setActiveWorkspace(workspaceId: string | null): void {
    if (workspaceId === this.state.activeWorkspaceId) return
    this.patch({ activeWorkspaceId: workspaceId, locateNotice: null, locateError: null })
    if (workspaceId) this.loadIfNeeded(workspaceId)
  }

  private loadIfNeeded(ws: string): void {
    const s = this.state
    if (!this.directoryBootstrapped) return
    const entry = s.workspaces.find(w => w.workspace_id === ws)
    if (!entry?.available || s.loadedFilterKey[ws] === this.filterKey()) return
    if (this.refreshes.get(ws)?.generation === this.generation) return
    void this.refreshWorkspace(ws)
  }

  resetForInstance(nextList?: WorkspaceList): void {
    this.registryTicket += 1
    this.generation += 1
    this.workspaceListLoad = null
    this.directoryLoad = null
    this.directoryBatchReady = null
    this.directoryBootstrapped = false
    this.resetWindows.clear()
    this.workspaceRequests.clear()
    this.windowMoves.clear()
    this.refreshes.clear()
    this.createKeys.clear()
    const items = nextList?.items ?? []
    this.patch({
      workspaces: items,
      workspacesLoaded: nextList !== undefined,
      workspacesRevision: nextList?.revision ?? 0,
      groupStatus: this.statusMap(items),
      loading: false,
      error: null,
      ...emptyMaps(),
    })
  }

  fetchWorkspaces(options: { force?: boolean } = {}): Promise<WorkspaceList> {
    if (!options.force) {
      if (this.workspaceListLoad) return this.workspaceListLoad
      if (this.state.workspacesLoaded) {
        return Promise.resolve({ items: this.state.workspaces, revision: this.state.workspacesRevision })
      }
    }
    const ticket = this.registryTicket
    const promise = this.client.workspaces().then(
      list => {
        if (ticket === this.registryTicket) {
          this.patch({ workspaces: list.items, workspacesRevision: list.revision, workspacesLoaded: true, error: null })
        }
        return list
      },
      error => {
        if (ticket === this.registryTicket) this.patch({ error: '工作区加载失败，请重试。' })
        throw error
      },
    ).finally(() => {
      if (this.workspaceListLoad === promise) this.workspaceListLoad = null
    })
    this.workspaceListLoad = promise
    return promise
  }

  ensureLoaded(): Promise<void> {
    if (this.directoryLoad) return this.directoryLoad
    if (this.directoryBootstrapped && !this.state.error) return Promise.resolve()
    return this.loadAll({ force: false })
  }

  async firstActiveSession(workspace: string): Promise<string | null> {
    if (!this.hasFilter()) {
      if (!this.directoryBootstrapped && !this.directoryLoad && typeof this.client.workspaces === 'function') {
        void this.ensureLoaded()
      }
      if (this.directoryBatchReady) await this.directoryBatchReady.catch(() => {})
      const s = this.state
      const entry = s.workspaces.find(w => w.workspace_id === workspace)
      if (entry && !entry.available) return null
      const ready = s.sessions[workspace] !== undefined && s.loadedFilterKey[workspace] === this.filterKey() &&
        !s.windowCursors[workspace]?.length && !s.errors[workspace]
      if (!ready) {
        const active = this.refreshes.get(workspace)
        if (active?.generation === this.generation) await active.done.catch(() => false)
        else if (entry?.available) await this.refreshWorkspace(workspace)
      }
      const after = this.state
      if (!this.hasFilter() && after.sessions[workspace] !== undefined &&
        !after.windowCursors[workspace]?.length && !after.errors[workspace]) {
        return after.sessions[workspace][0]?.session_id ?? null
      }
    }
    return (await this.client.searchSessions(workspace)).sessions[0]?.session_id ?? null
  }

  loadAll(options: { force?: boolean } = { force: true }): Promise<void> {
    const force = options.force ?? true
    const load = this.loadRegistry(force).finally(() => {
      if (this.directoryLoad === load) this.directoryLoad = null
    })
    this.directoryLoad = load
    return load
  }

  private async loadRegistry(force = true): Promise<void> {
    const ticket = ++this.registryTicket
    this.generation++
    let resolveReady!: () => void
    const ready = new Promise<void>(r => { resolveReady = r })
    this.directoryBatchReady = ready
    this.patch({ loading: true, loadingMore: {}, error: null, searchProgress: null })
    try {
      const list = await this.fetchWorkspaces({ force })
      if (ticket !== this.registryTicket) return
      const runGen = this.generation
      const key = this.filterKey()
      const s = this.state
      const ids = list.items.map(w => w.workspace_id)
      const groupStatus: Record<string, SidebarGroupStatus> = {}
      const loadedFilterKey: Record<string, string> = {}
      const targets: string[] = []
      for (const w of list.items) {
        const id = w.workspace_id
        if (!w.available) { groupStatus[id] = 'unavailable'; continue }
        if (this.isTarget(w)) {
          targets.push(id)
          groupStatus[id] = s.groupStatus[id] ?? 'idle'
          if (s.loadedFilterKey[id] === key) loadedFilterKey[id] = key
        } else {
          groupStatus[id] = 'idle'
        }
      }
      this.patch({ workspaces: list.items, workspacesRevision: list.revision, workspacesLoaded: true, groupStatus, loadedFilterKey })
      const batch = this.runBatch(targets, runGen, false, this.hasFilter())
      resolveReady()
      await batch
      if (ticket !== this.registryTicket) return
      this.directoryBootstrapped = true
      if (this.state.activeWorkspaceId) this.loadIfNeeded(this.state.activeWorkspaceId)
      if (runGen !== this.generation) return
      const cur = this.state
      this.patch({
        workspaces: list.items,
        workspacesRevision: list.revision,
        workspacesLoaded: true,
        loading: false,
        searchProgress: null,
        sessions: Object.fromEntries(ids.map(id => [id, cur.sessions[id] ?? []])),
        nextCursor: Object.fromEntries(ids.map(id => [id, cur.nextCursor[id] ?? null])),
        errors: Object.fromEntries(ids.flatMap(id => cur.errors[id] ? [[id, cur.errors[id]]] : [])),
      })
    } catch {
      if (ticket !== this.registryTicket) return
      this.patch({ loading: false, searchProgress: null, error: '工作区加载失败，请重试。' })
    } finally {
      resolveReady()
      if (this.directoryBatchReady === ready) this.directoryBatchReady = null
    }
  }

  private fetchPage(ws: string, limit = SESSION_PAGE_SIZE, cursor?: string, opts?: ReadWindowOpts) {
    const { committedSearch, archived, includeExecution } = this.state
    return this.client.searchSessions(ws, committedSearch, archived, cursor, includeExecution, limit, opts)
  }

  private windowSize(ws: string, minimum = 0) {
    const s = this.state
    return Math.min(MAX_SESSION_WINDOW, Math.max(SESSION_PAGE_SIZE, minimum, s.sessions[ws]?.length ?? 0, s.visible[ws] ?? 0))
  }

  async refreshWorkspace(workspace: string, minSize = 0): Promise<void> {
    try { await this.requestWorkspace(workspace, minSize) } catch { /* surfaced */ }
  }

  async syncWorkspace(workspace: string): Promise<void> {
    let done = this.requestWorkspace(workspace, 0)
    while (!await done) {
      const cur = this.refreshes.get(workspace)
      done = cur?.generation === this.generation ? cur.done : this.requestWorkspace(workspace, 0)
    }
  }

  private requestWorkspace(ws: string, minSize: number, reset = false): Promise<boolean> {
    const generation = this.generation
    const active = this.refreshes.get(ws)
    if (active?.generation === generation) {
      active.again = true
      active.minSize = Math.max(active.minSize, minSize)
      return active.done
    }
    reset ||= this.resetWindows.has(ws)
    const req: DirectoryRefresh = { generation, again: false, minSize, reset, done: Promise.resolve(false) }
    this.refreshes.set(ws, req)
    req.done = this.refreshWindow(ws, req)
    return req.done
  }

  private async refreshWindow(ws: string, req: DirectoryRefresh): Promise<boolean> {
    try {
      while (req.generation === this.generation) {
        const move = this.windowMoves.get(ws)
        if (move?.generation === req.generation) await move.done
        if (req.generation !== this.generation) break
        req.again = false
        const s = this.state
        const cursors = req.reset ? [] : s.windowCursors[ws] ?? []
        const size = req.reset ? SESSION_PAGE_SIZE : this.windowSize(ws, req.minSize)
        const reveal = req.reset ? DEFAULT_VISIBLE_SESSIONS : undefined
        const digest = !req.reset && cursors.length > 0 ? s.orderDigest[ws] ?? undefined : undefined
        const ok = await this.readWindow(ws, cursors, size, reveal, () => !req.again,
          digest ? { includeOrderDigest: true, expectedOrderDigest: digest } : undefined)
        if (ok && !req.again && req.generation === this.generation) {
          this.resetWindows.delete(ws)
          return true
        }
      }
      return false
    } finally {
      if (this.refreshes.get(ws) === req) this.refreshes.delete(ws)
    }
  }

  private async readWindow(
    ws: string, cursors: string[], limit: number, reveal?: number, wanted = () => true, opts?: ReadWindowOpts,
  ): Promise<boolean> {
    const gen = this.generation
    const reqId = (this.workspaceRequests.get(ws) ?? 0) + 1
    this.workspaceRequests.set(ws, reqId)
    const active = () => gen === this.generation && reqId === this.workspaceRequests.get(ws) && wanted()
    if (active()) this.patch({ groupStatus: withKey(this.state.groupStatus, ws, 'loading') })
    while (active()) {
      try {
        const rows = this.state.sessions[ws]
        const page = await this.fetchPage(ws, limit, cursors.at(-1), opts)
        if (!active()) break
        if (rows !== this.state.sessions[ws]) continue
        const s = this.state
        this.patch({
          sessions: withKey(s.sessions, ws, page.sessions),
          nextCursor: withKey(s.nextCursor, ws, page.next_cursor),
          windowCursors: withKey(s.windowCursors, ws, cursors),
          ...(reveal === undefined ? {} : { visible: withKey(s.visible, ws, reveal) }),
          errors: withKey(s.errors, ws, ''),
          groupStatus: withKey(s.groupStatus, ws, 'loaded'),
          loadedFilterKey: withKey(s.loadedFilterKey, ws, this.filterKey()),
          staleWithError: withKey(s.staleWithError, ws, false),
          orderDigest: withKey(s.orderDigest, ws, page.order_digest ?? null),
          ...(opts?.keepOrderStale ? {} : { orderStale: withKey(s.orderStale, ws, false) }),
        })
        return true
      } catch (error) {
        if (!active()) break
        const s = this.state
        if (opts?.expectedOrderDigest && isOrderStaleError(error)) {
          this.patch({
            windowCursors: withKey(s.windowCursors, ws, []),
            orderDigest: withKey(s.orderDigest, ws, null),
            orderStale: withKey(s.orderStale, ws, true),
            visible: withKey(s.visible, ws, DEFAULT_VISIBLE_SESSIONS),
          })
          return this.readWindow(ws, [], SESSION_PAGE_SIZE, DEFAULT_VISIBLE_SESSIONS, wanted,
            { includeOrderDigest: true, keepOrderStale: true })
        }
        const staleRows = s.loadedFilterKey[ws] === this.filterKey() && (s.sessions[ws]?.length ?? 0) > 0
        this.patch({
          errors: withKey(s.errors, ws, '会话列表加载失败'),
          groupStatus: withKey(s.groupStatus, ws, 'error'),
          staleWithError: withKey(s.staleWithError, ws, staleRows),
        })
        throw error
      }
    }
    return false
  }

  async moveWindow(ws: string, direction: 'older' | 'newer'): Promise<void> {
    const gen = this.generation
    if (this.windowMoves.get(ws)?.generation === gen) return
    const run = async () => {
      const s = this.state
      const current = s.windowCursors[ws] ?? []
      const next = s.nextCursor[ws]
      if (direction === 'older' ? !next : !current.length) return
      let digest = s.orderDigest[ws] ?? null
      if (direction === 'older' && current.length === 0 && !digest) {
        const prevIds = (s.sessions[ws] ?? []).map(r => r.session_id)
        const ok = await this.readWindow(ws, [], Math.max(MAX_SESSION_WINDOW, prevIds.length), undefined,
          () => gen === this.generation, { includeOrderDigest: true }).catch(() => false)
        if (!ok || gen !== this.generation) return
        const freshIds = (this.state.sessions[ws] ?? []).map(r => r.session_id)
        if (freshIds.length !== prevIds.length || freshIds.some((id, i) => id !== prevIds[i])) {
          this.patch({ orderStale: withKey(this.state.orderStale, ws, true) })
          return
        }
        digest = this.state.orderDigest[ws] ?? null
        if (!digest || !this.state.nextCursor[ws]) return
      }
      if (!digest) {
        this.patch({ orderStale: withKey(this.state.orderStale, ws, true) })
        await this.readWindow(ws, [], SESSION_PAGE_SIZE, DEFAULT_VISIBLE_SESSIONS,
          () => gen === this.generation, { includeOrderDigest: true, keepOrderStale: true }).catch(() => {})
        return
      }
      const cur = this.state.windowCursors[ws] ?? []
      const nxt = this.state.nextCursor[ws]
      if (direction === 'older' ? !nxt : !cur.length) return
      const cursors = direction === 'older' && nxt ? [...cur, nxt] : cur.slice(0, -1)
      await this.readWindow(ws, cursors, MAX_SESSION_WINDOW,
        direction === 'older' ? DEFAULT_VISIBLE_SESSIONS : MAX_SESSION_WINDOW,
        () => gen === this.generation, { includeOrderDigest: true, expectedOrderDigest: digest }).catch(() => {})
    }
    const move = { generation: gen, done: run() }
    this.windowMoves.set(ws, move)
    try { await move.done } finally { if (this.windowMoves.get(ws) === move) this.windowMoves.delete(ws) }
  }

  async loadMore(ws: string): Promise<void> {
    const s = this.state
    if (s.loading || s.loadingMore[ws]) return
    const loaded = s.sessions[ws] ?? []
    const visible = s.visible[ws] ?? DEFAULT_VISIBLE_SESSIONS
    if (visible < loaded.length) {
      this.patch({ visible: withKey(s.visible, ws, visible + REVEAL_STEP) })
      return
    }
    if (s.nextCursor[ws] && loaded.length < MAX_SESSION_WINDOW) {
      const gen = this.generation
      this.patch({ loadingMore: withKey(s.loadingMore, ws, true) })
      try {
        await this.refreshWorkspace(ws, Math.max(SESSION_PAGE_SIZE, loaded.length) + SESSION_PAGE_SIZE)
        if (gen === this.generation && !this.state.errors[ws]) {
          this.patch({ visible: withKey(this.state.visible, ws, visible + REVEAL_STEP) })
        }
      } finally {
        if (gen === this.generation) this.patch({ loadingMore: withKey(this.state.loadingMore, ws, false) })
      }
    }
  }

  toggleCollapsed(ws: string) {
    const collapsed = !this.state.collapsed[ws]
    this.patch({ collapsed: withKey(this.state.collapsed, ws, collapsed) })
    this.persistCollapsed()
    if (!collapsed) this.loadIfNeeded(ws)
  }

  expandGroup(ws: string) {
    if (this.state.collapsed[ws]) {
      this.patch({ collapsed: withKey(this.state.collapsed, ws, false) })
      this.persistCollapsed()
    }
    this.loadIfNeeded(ws)
  }

  private persistCollapsed() {
    try { this.storage?.setItem(SIDEBAR_COLLAPSED_KEY, JSON.stringify(this.state.collapsed)) } catch { /* private */ }
  }

  setSearchOpen(open: boolean) {
    if (!open) {
      if (this.searchTimer !== null) clearTimeout(this.searchTimer)
      this.searchTimer = null
      const had = this.state.committedSearch !== ''
      this.patch({ searchOpen: false, search: '', committedSearch: '' })
      if (had) void this.reloadAllLists()
      return
    }
    this.patch({ searchOpen: true })
  }

  setSearch(text: string) {
    this.patch({ search: text })
    if (this.searchTimer !== null) clearTimeout(this.searchTimer)
    if (text === this.state.committedSearch) return
    this.searchTimer = setTimeout(() => {
      this.searchTimer = null
      this.patch({ committedSearch: this.state.search })
      void this.reloadAllLists()
    }, this.debounceMs)
  }

  setArchived(archived: boolean) {
    this.patch({ archived })
    void this.reloadAllLists()
  }

  setIncludeExecution(includeExecution: boolean) {
    this.patch({ includeExecution })
    void this.reloadAllLists()
  }

  clearFilters() {
    if (!this.state.archived && !this.state.includeExecution) return
    this.patch({ archived: false, includeExecution: false })
    void this.reloadAllLists()
  }

  private clearForReload(loading = true): number {
    const gen = ++this.generation
    this.patch({ ...emptyMaps(), groupStatus: this.statusMap(), loading })
    return gen
  }

  private async reloadAllLists(): Promise<void> {
    const gen = this.clearForReload(true)
    if (this.workspaceListLoad && this.state.workspaces.length === 0) {
      await this.workspaceListLoad.catch(() => {})
      if (gen !== this.generation) return
    } else if (this.directoryLoad && this.state.workspaces.length === 0) {
      return this.directoryLoad
    }
    const targets = this.state.workspaces.filter(w => this.isTarget(w)).map(w => w.workspace_id)
    this.resetWindows = new Set(targets)
    await this.runBatch(targets, gen, true, this.hasFilter())
  }

  async locateCurrentSession(ws: string, sid: string): Promise<boolean> {
    const gen = this.generation
    const { committedSearch, archived, includeExecution } = this.state
    this.patch({ locateError: null })
    let res: LocateSessionResponse
    try {
      res = await this.client.locateSession(ws, sid, {
        search: committedSearch, archived, includeExecution, windowSize: MAX_SESSION_WINDOW,
      })
    } catch {
      if (gen === this.generation) this.patch({ locateError: '定位会话失败，请重试。' })
      return false
    }
    if (gen !== this.generation) return false
    if (!res.found) {
      this.patch({ locateError: '当前会话已不存在或不可定位。', locateNotice: null })
      return false
    }
    const conflicts = new Set(res.conflicting_filters ?? [])
    const cleared: string[] = []
    let nextSearch = committedSearch
    let nextArchived = archived
    let nextExec = includeExecution
    if (conflicts.has('search')) {
      if (this.searchTimer !== null) { clearTimeout(this.searchTimer); this.searchTimer = null }
      nextSearch = ''
      cleared.push('搜索关键词')
    }
    if (conflicts.has('archived')) {
      nextArchived = res.session.lifecycle === 'archived'
      cleared.push(archived ? '仅看已归档' : '仅看未归档')
    }
    if (conflicts.has('include_execution') || conflicts.has('includeExecution')) {
      nextExec = true
      cleared.push('隐藏执行会话')
    }
    if (this.state.collapsed[ws]) {
      this.patch({ collapsed: withKey(this.state.collapsed, ws, false) })
      this.persistCollapsed()
    }
    const notice = cleared.length ? `已清除冲突筛选：${cleared.join('、')}` : null
    const changed = nextSearch !== committedSearch || nextArchived !== archived || nextExec !== includeExecution
    const targetGen = changed ? this.clearForReload(false) : gen
    if (changed) {
      this.patch({ search: nextSearch, committedSearch: nextSearch, archived: nextArchived, includeExecution: nextExec, locateNotice: notice })
    } else {
      this.patch({ locateNotice: notice })
    }
    const cursors: string[] = []
    for (let off = MAX_SESSION_WINDOW; off <= res.window_offset; off += MAX_SESSION_WINDOW) cursors.push(String(off))
    const limit = res.window_offset > 0 ? MAX_SESSION_WINDOW : Math.min(MAX_SESSION_WINDOW, Math.max(SESSION_PAGE_SIZE, res.window_index + 1))
    const reveal = Math.max(this.state.visible[ws] ?? DEFAULT_VISIBLE_SESSIONS, res.window_index + 1)
    const ok = await this.readWindow(ws, cursors, limit, reveal, () => targetGen === this.generation,
      res.window_offset > 0 ? { includeOrderDigest: true, expectedOrderDigest: res.order_digest ?? undefined } : undefined).catch(() => false)
    if (changed && targetGen === this.generation) {
      const others = this.state.workspaces.filter(w => w.workspace_id !== ws && this.isTarget(w)).map(w => w.workspace_id)
      if (others.length) void this.runBatch(others, targetGen, true, this.hasFilter())
    }
    return ok
  }

  upsertSession(ws: string, session: SessionWire) {
    if ((session.lifecycle === 'archived') !== this.state.archived) { this.removeSession(ws, session.session_id); return }
    if (this.state.committedSearch) { void this.refreshWorkspace(ws); return }
    const current = this.state.sessions[ws] ?? []
    if (this.state.windowCursors[ws]?.length && !current.some(r => r.session_id === session.session_id)) return
    const rows = mergeSessions(current, session)
    if (rows !== current) this.patch({ sessions: withKey(this.state.sessions, ws, rows.slice(0, MAX_SESSION_WINDOW)) })
  }

  async createSession(ws: string, options: { upsert?: boolean; key?: string } = {}): Promise<SessionWire> {
    if (options.key) return this.client.createChatSession(ws, options.key)
    const key = this.createKeys.get(ws) ?? commandId('chat_session')
    try {
      const session = await this.client.createChatSession(ws, key)
      this.createKeys.delete(ws)
      if (options.upsert !== false) { this.expandGroup(ws); this.upsertSession(ws, session) }
      return session
    } catch (error) {
      this.createKeys.set(ws, key)
      throw error
    }
  }

  async applyMetadataUpdate(ws: string, session: SessionWire, metadata: SessionMetadata) {
    const row = this.state.sessions[ws]?.find(item => item.session_id === session.session_id) ?? session
    const info = { ...row, metadata }
    if (this.state.committedSearch || this.state.windowCursors[ws]?.length) await this.refreshWorkspace(ws)
    else this.upsertSession(ws, info)
  }

  private async mutateMetadata(ws: string, session: SessionWire, body: { title?: string; pinned?: boolean }) {
    const value = await this.client.sessionMetadata(ws, session.session_id, {
      command_id: commandId('sidebar_session'), expected_revision: session.metadata?.revision ?? 0, ...body,
    })
    await this.applyMetadataUpdate(ws, session, value.metadata)
  }

  renameSession(ws: string, session: SessionWire, title: string) { return this.mutateMetadata(ws, session, { title }) }
  togglePinned(ws: string, session: SessionWire) { return this.mutateMetadata(ws, session, { pinned: !session.metadata?.pinned }) }

  applyLifecycleSession(ws: string, session: SessionWire, archive: boolean, fallbackRow?: SessionWire) {
    if (archive !== this.state.archived) { this.removeSession(ws, session.session_id); return }
    const row = this.state.sessions[ws]?.find(item => item.session_id === session.session_id) ?? fallbackRow ?? session
    this.upsertSession(ws, mergeSession(row, session))
  }

  async setArchivedSession(ws: string, session: SessionWire, archive: boolean) {
    const value = await this.client.sessionLifecycle(
      ws, session.session_id, archive ? 'archive' : 'unarchive', session.updated_at, commandId('sidebar_lifecycle'),
    )
    this.applyLifecycleSession(ws, value.session, archive, session)
  }

  removeSession(ws: string, sessionId: string) {
    const current = this.state.sessions[ws]
    if (current === undefined) return
    const rows = current.filter(row => row.session_id !== sessionId)
    if (rows.length !== current.length) this.patch({ sessions: withKey(this.state.sessions, ws, rows) })
  }
}
