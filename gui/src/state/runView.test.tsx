// @vitest-environment jsdom
import { act } from '@testing-library/react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, type ApiClient } from '../api/client'
import type { RunViewWire } from '../api/types'
import type { SyncStore } from './sync'
import { useRunView } from './runView'

function projection(rowVersion: number, nodeEventSeq = 0, withView = true) {
  return {
    run: { row_version: rowVersion, status: 'completed', root_task_run_id: 'task_root' },
    view: withView ? { nodes: [] } : null,
    nodeEventSeq,
  }
}

function makeHarness() {
  let current = {
    workflowRuns: new Map([['wrun_1', projection(1)], ['wrun_2', projection(1)]]),
    tasks: new Map<string, {row_version: number}>(),
    connection: 'live',
  }
  const listeners = new Set<() => void>()
  let subscriptions = 0
  const store = {
    getState: () => current,
    subscribe: (listener: () => void) => {
      subscriptions += 1
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    update(rowVersion: number) {
      current.workflowRuns.set('wrun_1', projection(rowVersion))
      listeners.forEach(listener => listener())
    },
    nodeEvent(sequence: number) {
      current.workflowRuns.set('wrun_1', projection(1, sequence, false))
      listeners.forEach(listener => listener())
    },
    updateTask(id: string, version: number) {
      current.tasks.set(id, {row_version: version})
      listeners.forEach(listener => listener())
    },
    connect(connection: string) {
      current.connection = connection
      listeners.forEach(listener => listener())
    },
    get subscriptionCount() { return subscriptions },
  } as unknown as SyncStore & {
    update: (rowVersion: number) => void; subscriptionCount: number
    nodeEvent: (sequence: number) => void
    updateTask: (id: string, version: number) => void; connect: (connection: string) => void
  }
  const views: RunViewWire[] = []
  const client = {
    getRunView: vi.fn(async () => {
      const view = {} as RunViewWire
      views.push(view)
      return view
    }),
  } as unknown as ApiClient
  return { store, client, views }
}

function Probe({ client, store, enabled = true, runId = 'wrun_1' }: { client: ApiClient; store: SyncStore; enabled?: boolean; runId?: string }) {
  const {view, error, retry} = useRunView(client, store, runId, enabled)
  return <><output>{error ?? (view === null ? 'empty' : view.run?.workflow_run_id ?? 'ready')}</output><button onClick={retry}>重试</button></>
}

describe('shared run view resource', () => {
  let root: Root | null = null
  let container: HTMLDivElement | null = null

  afterEach(() => {
    vi.useRealTimers()
    if (root !== null) act(() => root?.unmount())
    container?.remove()
    root = null
    container = null
  })

  it('deduplicates consumers and refetches once after a durable run change', async () => {
    vi.useFakeTimers()
    const harness = makeHarness()
    let settle!: (view: RunViewWire) => void
    vi.mocked(harness.client.getRunView).mockImplementationOnce(() => new Promise(resolve => { settle = resolve }))
    container = document.createElement('div')
    root = createRoot(container)
    act(() => root?.render(<><Probe client={harness.client} store={harness.store} /><Probe client={harness.client} store={harness.store} /></>))
    await act(async () => { await Promise.resolve() })
    expect(harness.client.getRunView).toHaveBeenCalledTimes(1)
    expect(harness.store.subscriptionCount).toBe(1)

    act(() => { harness.store.update(2); harness.store.update(3) })
    await act(async () => vi.advanceTimersByTime(150))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(1)
    await act(async () => settle({} as RunViewWire))
    await act(async () => {
      vi.advanceTimersByTime(150)
      await Promise.resolve()
    })
    expect(harness.client.getRunView).toHaveBeenCalledTimes(2)
  })

  it('does not subscribe or fetch while an inspector tab is inactive', async () => {
    const harness = makeHarness()
    container = document.createElement('div')
    root = createRoot(container)
    act(() => root?.render(<Probe client={harness.client} store={harness.store} enabled={false} />))
    await act(async () => { await Promise.resolve() })
    expect(harness.client.getRunView).not.toHaveBeenCalled()
    expect(harness.store.subscriptionCount).toBe(0)

    act(() => root?.render(<Probe client={harness.client} store={harness.store} enabled />))
    await act(async () => { await Promise.resolve() })
    expect(harness.client.getRunView).toHaveBeenCalledTimes(1)
    expect(harness.store.subscriptionCount).toBe(1)
  })

  it('can retry a missing view without repeatedly requesting it', async () => {
    vi.useFakeTimers()
    const harness = makeHarness()
    vi.mocked(harness.client.getRunView).mockRejectedValueOnce(new ApiError(404, 'not_found', 'missing'))
    container = document.createElement('div')
    root = createRoot(container)
    await act(async () => root?.render(<Probe client={harness.client} store={harness.store} />))
    await act(async () => vi.advanceTimersByTime(3000))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(1)
    expect(container.textContent).toContain('找不到此运行')
    await act(async () => container?.querySelector('button')?.click())
    expect(harness.client.getRunView).toHaveBeenCalledTimes(2)
    expect(container.textContent).toContain('ready')
  })

  it('retries on reconnect and refetches only for the selected terminal run’s root task', async () => {
    vi.useFakeTimers()
    const harness = makeHarness()
    vi.mocked(harness.client.getRunView).mockRejectedValueOnce(new Error('network'))
    container = document.createElement('div')
    root = createRoot(container)
    await act(async () => root?.render(<Probe client={harness.client} store={harness.store} />))
    act(() => harness.store.updateTask('task_other', 2))
    await act(async () => vi.advanceTimersByTime(1000))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(1)
    act(() => { harness.store.connect('reconnecting'); harness.store.connect('live') })
    await act(async () => vi.advanceTimersByTime(150))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(2)
    act(() => harness.store.updateTask('task_root', 2))
    await act(async () => vi.advanceTimersByTime(150))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(3)
  })

  it('refetches on node-only progress after reconnect with an unchanged run summary', async () => {
    vi.useFakeTimers()
    const harness = makeHarness()
    harness.store.nodeEvent(0)
    container = document.createElement('div')
    root = createRoot(container)
    await act(async () => root?.render(<Probe client={harness.client} store={harness.store} />))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(1)
    act(() => { harness.store.connect('reconnecting'); harness.store.connect('live') })
    await act(async () => vi.advanceTimersByTime(150))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(2)
    act(() => harness.store.nodeEvent(1))
    await act(async () => vi.advanceTimersByTime(150))
    expect(harness.client.getRunView).toHaveBeenCalledTimes(3)
  })

  it('does not replace a new selection with a result from the previous request', async () => {
    const harness = makeHarness()
    let settle!: (view: RunViewWire) => void
    vi.mocked(harness.client.getRunView).mockImplementationOnce(() => new Promise(resolve => { settle = resolve }))
    container = document.createElement('div')
    root = createRoot(container)
    await act(async () => root?.render(<Probe client={harness.client} store={harness.store} />))
    await act(async () => root?.render(<Probe client={harness.client} store={harness.store} runId="wrun_2" />))
    await act(async () => settle({run: { workflow_run_id: 'wrun_1' }} as RunViewWire))
    expect(container.textContent).toContain('ready')
    expect(container.textContent).not.toContain('wrun_1')
  })
})
