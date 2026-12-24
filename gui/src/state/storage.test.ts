// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { SafeStorage } from './storage'

describe('SafeStorage', () => {
  it('falls back to memory and caches status when the backing getter throws', () => {
    const store = new SafeStorage('session', () => {
      throw new DOMException('blocked', 'SecurityError')
    })
    const initial = store.getStatus()
    expect(store.getStatus()).toBe(initial)
    expect(initial.persistent).toBe(false)
    expect(initial.reason).toBe('unavailable')
    expect(initial.scopeNotice).toContain('内存')

    store.setItem('morrow.workspace', 'ws_1')
    expect(store.getItem('morrow.workspace')).toBe('ws_1')
    expect(store.length).toBe(1)
    expect(store.key(0)).toBe('morrow.workspace')
    store.removeItem('morrow.workspace')
    expect(store.getItem('morrow.workspace')).toBeNull()
  })

  it('retains writes in memory and reports quota scope when setItem throws QuotaExceededError', () => {
    const backing = new Map<string, string>()
    const quotaStorage: Storage = {
      get length() { return backing.size },
      clear() { backing.clear() },
      getItem(k) { return backing.get(k) ?? null },
      key(i) { return [...backing.keys()][i] ?? null },
      removeItem(k) { backing.delete(k) },
      setItem() { throw new DOMException('full', 'QuotaExceededError') },
    }
    const store = new SafeStorage('local', () => quotaStorage)
    expect(store.getStatus().persistent).toBe(true)

    let notified = 0
    store.subscribe(() => { notified += 1 })
    store.setItem('morrow.appearance.theme', 'dark')

    expect(notified).toBe(1)
    const status = store.getStatus()
    expect(status.persistent).toBe(false)
    expect(status.reason).toBe('quota')
    expect(status.scopeNotice).toContain('空间已满')
    expect(store.getItem('morrow.appearance.theme')).toBe('dark')
    expect(store.getStatus()).toBe(status)
  })
})
