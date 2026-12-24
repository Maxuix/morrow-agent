import { useCallback, useSyncExternalStore } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { RunViewWire } from '../api/types'
import type { SyncStore, WorkflowRunProjection } from './sync'

/**
 * Cheap change signature for a run projection: the run row version plus the
 * per-node row versions the store patches in place. Any status/node event
 * that touched the run moves this value, which schedules a view refetch.
 */
export function runProjectionSignature(projection: WorkflowRunProjection | undefined): string {
  if (projection === undefined) return 'absent'
  const nodes = projection.view?.nodes.map((item) => item.node.row_version).join(',') ?? 'noview'
  return `${projection.run.row_version}:${projection.run.status}:${projection.nodeEventSeq}:${nodes}`
}

const REFETCH_DEBOUNCE_MS = 150
const EMPTY_VIEW = { view: null, error: null } as const

interface RunViewSnapshot {
  view: RunViewWire | null
  error: string | null
}

function requestKey(store: SyncStore, runId: string, entry: RunViewEntry): string {
  const { workflowRuns, tasks } = store.getState()
  const projection = workflowRuns.get(runId)
  const run = projection?.run ?? entry.snapshot.view?.run
  const outcome = run && ['completed', 'failed', 'cancelled', 'superseded'].includes(run.status)
    ? tasks.get(run.root_task_run_id)?.row_version ?? '' : ''
  return `${runProjectionSignature(projection)}:${outcome}:${entry.reconnect}`
}

/**
 * One authoritative run view per run id: fetched on selection change, then
 * kept fresh off store events (a moved signature schedules a debounced
 * refetch). No polling loops; a transient failure leaves the previous view
 * on screen and the next store event retries.
 */
interface RunViewEntry {
  snapshot: RunViewSnapshot
  attemptedKey: string
  reconnect: number
  missing: boolean
  request: Promise<void> | null
  timer: ReturnType<typeof setTimeout> | null
  unsubscribe: (() => void) | null
  listeners: Set<() => void>
  client: ApiClient | null
  disposed: boolean
}

const cacheByStore = new WeakMap<SyncStore, Map<string, RunViewEntry>>()
const EMPTY_LISTENER = () => () => {}

function entryFor(store: SyncStore, runId: string): RunViewEntry {
  let cache = cacheByStore.get(store)
  if (cache === undefined) {
    cache = new Map()
    cacheByStore.set(store, cache)
  }
  let entry = cache.get(runId)
  if (entry === undefined) {
    entry = {
      snapshot: EMPTY_VIEW,
      attemptedKey: '',
      reconnect: 0,
      missing: false,
      request: null,
      timer: null,
      unsubscribe: null,
      listeners: new Set(),
      client: null,
      disposed: false,
    }
    cache.set(runId, entry)
  }
  return entry
}

function notify(entry: RunViewEntry): void {
  entry.listeners.forEach((listener) => listener())
}

function scheduleFetch(store: SyncStore, client: ApiClient, runId: string, entry: RunViewEntry): void {
  if (entry.disposed || entry.missing || entry.timer !== null || entry.request !== null ||
    requestKey(store, runId, entry) === entry.attemptedKey) return
  entry.timer = setTimeout(() => {
    if (entry.disposed) return
    entry.timer = null
    fetchRunView(store, client, runId, entry)
  }, REFETCH_DEBOUNCE_MS)
}

function fetchRunView(store: SyncStore, client: ApiClient, runId: string, entry: RunViewEntry): void {
  if (entry.disposed || entry.request !== null) return
  if (entry.timer !== null) clearTimeout(entry.timer)
  entry.timer = null
  entry.client = client
  entry.attemptedKey = requestKey(store, runId, entry)
  entry.missing = false
  entry.snapshot = { ...entry.snapshot, error: null }
  notify(entry)
  entry.request = client.getRunView(runId).then(
    (view) => {
      if (entry.disposed) return
      entry.snapshot = { view, error: null }
    },
    (error: unknown) => {
      if (entry.disposed) return
      entry.missing = error instanceof ApiError && error.status === 404
      entry.snapshot = {
        ...entry.snapshot,
        error: entry.missing ? '找不到此运行的详情。' : '运行详情读取失败。',
      }
    },
  ).finally(() => {
    if (entry.disposed) return
    entry.request = null
    notify(entry)
    // Cover a version change during the request. A failure alone never schedules work.
    scheduleFetch(store, client, runId, entry)
  })
}

function attachRunView(store: SyncStore, client: ApiClient, runId: string, listener: () => void): () => void {
  const entry = entryFor(store, runId)
  entry.disposed = false
  entry.listeners.add(listener)
  if (entry.client !== null && entry.client !== client) {
    entry.snapshot = EMPTY_VIEW
    entry.attemptedKey = ''
  }
  entry.client = client
  if (entry.unsubscribe === null) {
    let connection = store.getState().connection
    entry.unsubscribe = store.subscribe(() => {
      const current = store.getState().connection
      if (current === 'live' && (connection === 'reconnecting' || connection === 'offline')) {
        entry.reconnect += 1
      }
      connection = current
      scheduleFetch(store, client, runId, entry)
    })
  }
  if (!entry.attemptedKey) fetchRunView(store, client, runId, entry)
  return () => {
    entry.listeners.delete(listener)
    if (entry.listeners.size > 0) return
    if (entry.timer !== null) clearTimeout(entry.timer)
    entry.timer = null
    entry.unsubscribe?.()
    entry.unsubscribe = null
    entry.disposed = true
    entry.request = null
    cacheByStore.get(store)?.delete(runId)
  }
}

/**
 * One authoritative run view per store/run pair. TaskPlanPanel and
 * WorkflowPanel may both need the same view for control/detail composition;
 * this cache keeps one request, one debounced event subscription, and one
 * snapshot for both consumers.
 */
export function useRunView(
  client: ApiClient,
  store: SyncStore,
  runId: string | null,
  enabled = true,
) {
  const subscribe = useCallback(
    (listener: () => void) => !enabled || runId === null
      ? EMPTY_LISTENER()
      : attachRunView(store, client, runId, listener),
    [client, enabled, runId, store],
  )
  const getSnapshot = useCallback(
    () => !enabled || runId === null ? EMPTY_VIEW : cacheByStore.get(store)?.get(runId)?.snapshot ?? EMPTY_VIEW,
    [enabled, runId, store],
  )
  const snapshot = useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
  const retry = useCallback(() => {
    if (enabled && runId !== null) fetchRunView(store, client, runId, entryFor(store, runId))
  }, [client, enabled, runId, store])
  return { ...snapshot, retry }
}
