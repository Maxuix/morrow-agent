import { describe, expect, it } from 'vitest'
import { InspectorResourceCache, inspectorResourceKey } from './inspectorResources'

describe('InspectorResourceCache', () => {
  it('deduplicates an in-flight read and preserves the value on a normal read', async () => {
    const cache = new InspectorResourceCache()
    let calls = 0
    let resolve: ((value: string) => void) | undefined
    const loader = () => {
      calls += 1
      return new Promise<string>(done => { resolve = done })
    }

    const first = cache.load('context', loader)
    const second = cache.load('context', loader)
    expect(calls).toBe(1)
    resolve?.('frozen context')
    await Promise.all([first, second])
    expect(cache.read<string>('context')).toEqual({ data: 'frozen context', error: null, loading: false })
    await cache.load('context', loader)
    expect(calls).toBe(1)
  })

  it('keeps stale data visible during an explicit refresh and records a safe error', async () => {
    const cache = new InspectorResourceCache()
    await cache.load('learning', async () => ({ count: 1 }))
    const failed = cache.load('learning', async () => { throw new Error('temporary read failure') }, true)
    expect(cache.read<{ count: number }>('learning')).toEqual({ data: { count: 1 }, error: null, loading: true })
    await failed
    expect(cache.read<{ count: number }>('learning')).toEqual({ data: { count: 1 }, error: 'temporary read failure', loading: false })
  })

  it('makes target keys independent of object insertion order', () => {
    expect(inspectorResourceKey('context', 'ws', 'session', { agent: 'a', task: 't' }))
      .toBe(inspectorResourceKey('context', 'ws', 'session', { task: 't', agent: 'a' }))
  })

  it('coalesces 3 invalidations during in-flight A and reloads once with B only when visible (M08-05)', async () => {
    const cache = new InspectorResourceCache()
    let resolveA!: (v: string) => void
    let resolveB!: (v: string) => void
    let calls = 0
    const loader = () => {
      calls += 1
      return calls === 1
        ? new Promise<string>(r => { resolveA = r })
        : new Promise<string>(r => { resolveB = r })
    }

    // Active/visible key
    const release = cache.retainActive('k_vis', loader)
    const p1 = cache.load('k_vis', loader)
    expect(calls).toBe(1)
    cache.invalidate('k_vis')
    cache.invalidate('k_vis')
    cache.invalidate('k_vis')
    expect(calls).toBe(1)
    resolveA('stale_A')
    await p1
    // Invalidation coalesced into exactly 1 follow-up request B
    expect(calls).toBe(2)
    expect(cache.read<string>('k_vis').data).toBeNull()
    resolveB('fresh_B')
    await Promise.resolve()
    await Promise.resolve()
    expect(cache.read<string>('k_vis')).toEqual({ data: 'fresh_B', error: null, loading: false })
    expect(cache.readMeta('k_vis').stale).toBe(false)
    expect(cache.getStats().entries).toBe(1)
    expect(cache.getStats().activeSubscriptions).toBe(1)
    expect(cache.getStats().totalBytes).toBeGreaterThan(0)
    release()

    // Hidden key: stays pending without starting B until activated
    let hiddenCalls = 0
    let resolveHiddenA!: (v: string) => void
    const hiddenLoader = () => {
      hiddenCalls += 1
      return hiddenCalls === 1
        ? new Promise<string>(r => { resolveHiddenA = r })
        : Promise.resolve('hidden_B')
    }
    const ph = cache.load('k_hid', hiddenLoader)
    cache.invalidate('k_hid')
    cache.invalidate('k_hid')
    resolveHiddenA('hidden_stale_A')
    await ph
    expect(hiddenCalls).toBe(1)
    expect(cache.readMeta('k_hid').pendingReload).toBe(true)
    await cache.load('k_hid', hiddenLoader)
    expect(hiddenCalls).toBe(2)
    expect(cache.read<string>('k_hid').data).toBe('hidden_B')
  })

  it('keeps previous data and marks stale when refresh fails (M08-05)', async () => {
    const cache = new InspectorResourceCache()
    await cache.load('k_err', async () => 'good')
    await cache.load('k_err', async () => { throw new Error('503') }, true)
    expect(cache.read<string>('k_err')).toEqual({ data: 'good', error: '503', loading: false })
    expect(cache.readMeta('k_err').stale).toBe(true)
  })
})
