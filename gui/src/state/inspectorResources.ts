import { useCallback, useEffect, useRef, useSyncExternalStore } from 'react'

export interface InspectorResourceState<T> {
  data: T | null
  error: string | null
  loading: boolean
}

export interface InspectorResourceMeta {
  stale: boolean
  pendingReload: boolean
  generation: number
  lastUpdatedAt: number | null
  byteSize: number
}

export interface InspectorResourceStats {
  entries: number
  activeSubscriptions: number
  totalSubscriptions: number
  totalBytes: number
}

interface ResourceEntry<T> {
  state: InspectorResourceState<T>
  request: Promise<void> | null
  generation: number
  stale: boolean
  pendingReload: boolean
  lastUpdatedAt: number | null
  byteSize: number
  loader: (() => Promise<T>) | null
  activeConsumers: number
  listeners: Set<() => void>
  lastUsed: number
}

const MAX_RESOURCE_ENTRIES = 64

function estimateBytes(value: unknown): number {
  if (value === null || value === undefined) return 0
  try {
    return JSON.stringify(value).length * 2
  } catch {
    return 0
  }
}

/**
 * Small process-local cache for Inspector reads. The shell keeps inactive
 * bodies mounted, so the cache is deliberately separate from React body
 * state: a tab can be hidden without starting a request, while two consumers
 * of the same target still share one in-flight read.
 */
export class InspectorResourceCache {
  private readonly entries = new Map<string, ResourceEntry<unknown>>()
  private usage = 0

  read<T>(key: string): InspectorResourceState<T> {
    const entry = this.entry<T>(key)
    this.touch(entry)
    return entry.state
  }

  readMeta(key: string): InspectorResourceMeta {
    const e = this.entries.get(key)
    return e
      ? { stale: e.stale, pendingReload: e.pendingReload, generation: e.generation, lastUpdatedAt: e.lastUpdatedAt, byteSize: e.byteSize }
      : { stale: false, pendingReload: false, generation: 0, lastUpdatedAt: null, byteSize: 0 }
  }

  getStats(): InspectorResourceStats {
    let activeSubscriptions = 0, totalSubscriptions = 0, totalBytes = 0
    for (const e of this.entries.values()) {
      activeSubscriptions += e.activeConsumers
      totalSubscriptions += e.listeners.size
      totalBytes += e.byteSize
    }
    return { entries: this.entries.size, activeSubscriptions, totalSubscriptions, totalBytes }
  }

  subscribe(key: string, listener: () => void): () => void {
    const entry = this.entry(key)
    this.touch(entry)
    entry.listeners.add(listener)
    return () => entry.listeners.delete(listener)
  }

  retainActive<T>(key: string, loader: () => Promise<T>): () => void {
    const entry = this.entry<T>(key)
    entry.activeConsumers += 1
    entry.loader = loader
    return () => { entry.activeConsumers = Math.max(0, entry.activeConsumers - 1) }
  }

  load<T>(key: string, loader: () => Promise<T>, force = false): Promise<void> {
    const entry = this.entry<T>(key)
    this.touch(entry)
    entry.loader = loader
    if (!force && (entry.request !== null || (entry.state.data !== null && !entry.stale && !entry.pendingReload))) {
      return entry.request ?? Promise.resolve()
    }
    if (entry.request !== null) return entry.request
    const gen = ++entry.generation
    entry.pendingReload = false
    entry.state = { data: entry.state.data, error: null, loading: true }
    this.notify(entry)
    const request = loader().then(
      value => {
        if (gen !== entry.generation) return
        entry.stale = false
        entry.pendingReload = false
        entry.lastUpdatedAt = Date.now()
        entry.byteSize = estimateBytes(value)
        entry.state = { data: value, error: null, loading: false }
      },
      error => {
        if (gen !== entry.generation) return
        if (entry.state.data !== null) entry.stale = true
        entry.pendingReload = false
        entry.state = {
          data: entry.state.data,
          error: error instanceof Error ? error.message : '读取 Inspector 数据失败',
          loading: false,
        }
      },
    ).finally(() => {
      entry.request = null
      if (entry.pendingReload && entry.activeConsumers > 0 && entry.loader !== null) {
        this.notify(entry)
        void this.load(key, entry.loader as () => Promise<T>, true)
        return
      }
      if (gen !== entry.generation && entry.state.loading) entry.state = { ...entry.state, loading: false }
      this.notify(entry)
    })
    entry.request = request
    return request
  }

  invalidate(key: string, options: { reloadIfActive?: boolean } = {}): void {
    const entry = this.entries.get(key)
    if (!entry) return
    this.touch(entry)
    entry.generation += 1
    entry.stale = true
    entry.pendingReload = true
    this.notify(entry)
    if (options.reloadIfActive !== false && entry.request === null && entry.activeConsumers > 0 && entry.loader) {
      void this.load(key, entry.loader, true)
    }
  }

  invalidateMatching(predicate: (key: string) => boolean, options?: { reloadIfActive?: boolean }): void {
    for (const key of this.entries.keys()) if (predicate(key)) this.invalidate(key, options)
  }

  clear(): void {
    this.entries.clear()
    this.usage = 0
  }

  private entry<T>(key: string): ResourceEntry<T> {
    const current = this.entries.get(key)
    if (current !== undefined) return current as ResourceEntry<T>
    this.evictIdleEntries()
    const created: ResourceEntry<T> = {
      state: { data: null, error: null, loading: false },
      request: null,
      generation: 0,
      stale: false,
      pendingReload: false,
      lastUpdatedAt: null,
      byteSize: 0,
      loader: null,
      activeConsumers: 0,
      listeners: new Set(),
      lastUsed: ++this.usage,
    }
    this.entries.set(key, created as ResourceEntry<unknown>)
    return created
  }

  private touch(entry: ResourceEntry<unknown>): void {
    entry.lastUsed = ++this.usage
  }

  private evictIdleEntries(): void {
    if (this.entries.size < MAX_RESOURCE_ENTRIES) return
    const idle = [...this.entries.entries()]
      .filter(([, entry]) => entry.listeners.size === 0 && entry.request === null && entry.activeConsumers === 0)
      .sort(([, left], [, right]) => left.lastUsed - right.lastUsed)
    while (this.entries.size >= MAX_RESOURCE_ENTRIES && idle.length > 0) {
      const [key] = idle.shift()!
      this.entries.delete(key)
    }
  }

  private notify(entry: ResourceEntry<unknown>): void {
    entry.listeners.forEach(listener => listener())
  }
}

export const inspectorResources = new InspectorResourceCache()

export function inspectorResourceKey(
  kind: string,
  workspaceId: string | undefined,
  sessionId: string | undefined,
  target: Record<string, string | null | undefined> = {},
): string {
  return JSON.stringify([
    kind,
    workspaceId ?? null,
    sessionId ?? null,
    ...Object.keys(target).sort().map(key => [key, target[key] ?? null]),
  ])
}

export function useInspectorResource<T>(
  key: string,
  loader: () => Promise<T>,
  enabled: boolean,
): InspectorResourceState<T> & { stale: boolean; lastUpdatedAt: number | null; reload: () => Promise<void> } {
  const loaderRef = useRef(loader)
  loaderRef.current = loader
  const subscribe = useCallback(
    (listener: () => void) => inspectorResources.subscribe(key, listener),
    [key],
  )
  const getSnapshot = useCallback(() => inspectorResources.read<T>(key), [key])
  const state = useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
  const meta = inspectorResources.readMeta(key)
  useEffect(() => {
    if (!enabled) return
    const run = () => loaderRef.current()
    const release = inspectorResources.retainActive(key, run)
    const current = inspectorResources.read<T>(key)
    const currentMeta = inspectorResources.readMeta(key)
    if (currentMeta.pendingReload || currentMeta.stale || (current.data === null && current.error === null)) {
      void inspectorResources.load(key, run, currentMeta.pendingReload || currentMeta.stale)
    }
    return release
  }, [enabled, key])
  const reload = useCallback(
    () => inspectorResources.load(key, () => loaderRef.current(), true),
    [key],
  )
  return { ...state, stale: meta.stale, lastUpdatedAt: meta.lastUpdatedAt, reload }
}
