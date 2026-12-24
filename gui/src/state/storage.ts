/**
 * Safe browser storage access with transparent in-memory fallback.
 *
 * Calling `window.localStorage` / `window.sessionStorage` (even reading the
 * property getter) can throw SecurityError in locked-down contexts, and writes
 * can throw QuotaExceededError. Callers use `createBrowserSafeStorage(...)`
 * instead of touching globals directly so startup and state transitions never
 * crash, while UI banners can explain the reduced persistence scope when
 * storage degrades to memory.
 */

export type StorageKind = 'local' | 'session'
export type StorageDegradeReason = 'ok' | 'unavailable' | 'quota'

export interface StorageStatus {
  kind: StorageKind
  persistent: boolean
  reason: StorageDegradeReason
  scopeNotice: string | null
}

const SCOPE_NOTICES: Record<StorageKind, Record<Exclude<StorageDegradeReason, 'ok'>, string>> = {
  session: {
    unavailable: '浏览器会话存储不可用，当前工作区选择与未发送草稿仅保留在页面内存中，刷新后会重置。',
    quota: '浏览器会话存储空间已满，新写入的选择或草稿仅保留在页面内存中，刷新后可能丢失。',
  },
  local: {
    unavailable: '浏览器本地存储不可用，主题与侧栏折叠状态仅保留在页面内存中，刷新后会重置。',
    quota: '浏览器本地存储空间已满，主题与侧栏折叠状态仅保留在页面内存中，刷新后可能丢失。',
  },
}

export class SafeStorage implements Storage {
  readonly kind: StorageKind
  private readonly resolveBacking: () => Storage | null | undefined
  private readonly memory = new Map<string, string>()
  private readonly tombstones = new Set<string>()
  private clearedBacking = false
  private reason: StorageDegradeReason = 'ok'
  private cachedStatus: StorageStatus
  private listeners = new Set<() => void>()

  constructor(kind: StorageKind, resolveBacking: () => Storage | null | undefined) {
    this.kind = kind
    this.resolveBacking = resolveBacking
    this.cachedStatus = this.buildStatus('ok')
    this.probeBacking()
  }

  private buildStatus(reason: StorageDegradeReason): StorageStatus {
    return {
      kind: this.kind,
      persistent: reason === 'ok',
      reason,
      scopeNotice: reason === 'ok' ? null : SCOPE_NOTICES[this.kind][reason],
    }
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  getStatus = (): StorageStatus => this.cachedStatus

  private probeBacking(): Storage | null {
    try {
      const storage = this.resolveBacking()
      if (!storage) {
        this.markDegraded('unavailable')
        return null
      }
      return storage
    } catch {
      this.markDegraded('unavailable')
      return null
    }
  }

  private markDegraded(next: Exclude<StorageDegradeReason, 'ok'>) {
    if (this.reason === next) return
    if (this.reason === 'unavailable' && next === 'quota') return
    this.reason = next
    this.cachedStatus = this.buildStatus(next)
    for (const listener of this.listeners) listener()
  }

  private mergedKeys(): string[] {
    const keys: string[] = []
    const seen = new Set<string>()
    const backing = this.clearedBacking ? null : this.probeBacking()
    if (backing) {
      try {
        for (let i = 0; i < backing.length; i += 1) {
          const k = backing.key(i)
          if (k !== null && !this.tombstones.has(k) && !seen.has(k)) {
            seen.add(k)
            keys.push(k)
          }
        }
      } catch {
        this.markDegraded('unavailable')
      }
    }
    for (const k of this.memory.keys()) {
      if (!this.tombstones.has(k) && !seen.has(k)) {
        seen.add(k)
        keys.push(k)
      }
    }
    return keys
  }

  get length(): number {
    return this.mergedKeys().length
  }

  key(index: number): string | null {
    const keys = this.mergedKeys()
    return index >= 0 && index < keys.length ? keys[index] : null
  }

  clear(): void {
    this.memory.clear()
    this.tombstones.clear()
    this.clearedBacking = true
    const backing = this.probeBacking()
    if (!backing) return
    try {
      backing.clear()
      this.clearedBacking = false
    } catch {
      this.markDegraded('unavailable')
    }
  }

  getItem(key: string): string | null {
    if (this.tombstones.has(key)) return null
    if (this.memory.has(key)) return this.memory.get(key) ?? null
    if (this.clearedBacking) return null
    const backing = this.probeBacking()
    if (!backing) return null
    try {
      return backing.getItem(key)
    } catch {
      this.markDegraded('unavailable')
      return null
    }
  }

  setItem(key: string, value: string): void {
    const str = String(value)
    this.tombstones.delete(key)
    if (this.clearedBacking) {
      this.memory.set(key, str)
      return
    }
    const backing = this.probeBacking()
    if (!backing) {
      this.memory.set(key, str)
      return
    }
    try {
      backing.setItem(key, str)
      this.memory.delete(key)
    } catch (error) {
      this.memory.set(key, str)
      const name = typeof error === 'object' && error !== null && 'name' in error ? error.name : undefined
      const isQuota = name === 'QuotaExceededError' || name === 'NS_ERROR_DOM_QUOTA_REACHED'
      this.markDegraded(isQuota ? 'quota' : 'unavailable')
    }
  }

  removeItem(key: string): void {
    this.memory.delete(key)
    if (this.clearedBacking) return
    this.tombstones.add(key)
    const backing = this.probeBacking()
    if (!backing) return
    try {
      backing.removeItem(key)
      this.tombstones.delete(key)
    } catch {
      this.markDegraded('unavailable')
    }
  }
}

export function createBrowserSafeStorage(kind: StorageKind): SafeStorage {
  return new SafeStorage(kind, () => {
    if (typeof window === 'undefined') return null
    return kind === 'local' ? window.localStorage : window.sessionStorage
  })
}
