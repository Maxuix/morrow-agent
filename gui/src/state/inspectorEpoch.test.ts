// @vitest-environment jsdom
import { createElement, useEffect, useRef, useSyncExternalStore } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { InspectorStore, inspectorReducer } from './inspector'

function createMemoryStorage() {
  const map = new Map<string, string>()
  const setItem = vi.fn((key: string, value: string) => {
    map.set(key, value)
  })
  const getItem = vi.fn((key: string) => map.get(key) ?? null)
  return { map, setItem, getItem }
}

describe('InspectorStore.clearEvidenceTargets epoch & snapshot behavior', () => {
  const roots: Array<{ root: Root; container: HTMLDivElement }> = []

  afterEach(() => {
    while (roots.length > 0) {
      const entry = roots.pop()!
      act(() => {
        entry.root.unmount()
      })
      entry.container.remove()
    }
  })

  it('publishes a new snapshot and increments epoch without redundant storage writes when no explicit target exists', () => {
    const storage = createMemoryStorage()
    const store = new InspectorStore({ storage })
    store.setScope({ workspaceId: 'ws_1', sessionId: 'se_follow' })
    store.openInspectorTab('workflow', { workflowRunId: 'wr_keep' })
    store.openInspectorTab('changes')

    const writesBefore = storage.setItem.mock.calls.length
    const beforeState = store.getState()
    const beforeEpoch = store.getEvidenceEpoch()
    const listener = vi.fn()
    const unsubscribe = store.subscribe(listener)

    store.clearEvidenceTargets()

    const afterState = store.getState()
    expect(store.getEvidenceEpoch()).toBe(beforeEpoch + 1)
    expect(afterState).not.toBe(beforeState)
    expect(Object.is(beforeState, afterState)).toBe(false)
    expect(afterState).toEqual(beforeState)
    expect(afterState.targets.workflow).toEqual({ workflowRunId: 'wr_keep' })
    expect(listener).toHaveBeenCalledTimes(1)
    expect(storage.setItem).toHaveBeenCalledTimes(writesBefore)

    // Repeated return-to-latest in follow mode keeps advancing snapshot and epoch without writing storage.
    store.clearEvidenceTargets()

    const thirdState = store.getState()
    expect(store.getEvidenceEpoch()).toBe(beforeEpoch + 2)
    expect(thirdState).not.toBe(afterState)
    expect(thirdState).toEqual(afterState)
    expect(listener).toHaveBeenCalledTimes(2)
    expect(storage.setItem).toHaveBeenCalledTimes(writesBefore)
    unsubscribe()
  })

  it('does not trigger storage writes or quota warnings when clearing without explicit evidence targets', () => {
    let failWrites = false
    const setItem = vi.fn(() => {
      if (failWrites) throw new DOMException('quota', 'QuotaExceededError')
    })
    const store = new InspectorStore({
      storage: { getItem: () => null, setItem },
    })
    store.setScope({ workspaceId: 'ws_1', sessionId: 'se_quota' })
    store.openInspectorTab('changes')
    expect(store.getStorageWarning()).toBeNull()

    failWrites = true
    const beforeState = store.getState()
    const callsBefore = setItem.mock.calls.length

    store.clearEvidenceTargets()

    expect(setItem).toHaveBeenCalledTimes(callsBefore)
    expect(store.getStorageWarning()).toBeNull()
    expect(store.getState()).not.toBe(beforeState)
    expect(store.getEvidenceEpoch()).toBe(1)
  })

  it('still clears pinned evidence targets, persists once, and preserves non-evidence targets', () => {
    const storage = createMemoryStorage()
    const store = new InspectorStore({ storage })
    store.setScope({ workspaceId: 'ws_1', sessionId: 'se_pinned' })
    store.openInspectorTab('workflow', { workflowRunId: 'wr_keep' })
    store.openInspectorTab('artifacts', { taskRunId: 'task_1' })
    store.openInspectorTab('terminal')
    store.openInspectorTab('changes')

    const writesBefore = storage.setItem.mock.calls.length
    const beforeState = store.getState()
    const beforeEpoch = store.getEvidenceEpoch()

    store.clearEvidenceTargets()

    const afterState = store.getState()
    expect(store.getEvidenceEpoch()).toBe(beforeEpoch + 1)
    expect(afterState).not.toBe(beforeState)
    expect(afterState.targets.artifacts).toBeUndefined()
    expect(afterState.targets.terminal).toBeUndefined()
    expect(afterState.targets.changes).toBeUndefined()
    expect(afterState.targets.workflow).toEqual({ workflowRunId: 'wr_keep' })
    expect(storage.setItem).toHaveBeenCalledTimes(writesBefore + 1)

    const persisted = JSON.parse(storage.map.get('morrow.inspector.v1.ws_1.se_pinned')!)
    expect(persisted.targets).toEqual({ workflow: { workflowRunId: 'wr_keep' } })
  })

  it('keeps inspectorReducer no-op identity semantics when there are no evidence targets', () => {
    const store = new InspectorStore({ storage: null })
    store.setScope({ workspaceId: 'ws_1', sessionId: 'se_reducer' })
    store.openInspectorTab('workflow', { workflowRunId: 'wr_keep' })
    store.openInspectorTab('changes')
    const followState = store.getState()

    expect(inspectorReducer(followState, { type: 'clearEvidenceTargets' })).toBe(followState)

    store.openInspectorTab('changes', { taskRunId: 'task_pinned' })
    const pinnedState = store.getState()
    const reduced = inspectorReducer(pinnedState, { type: 'clearEvidenceTargets' })
    expect(reduced).not.toBe(pinnedState)
    expect(reduced.targets).toEqual({ workflow: { workflowRunId: 'wr_keep' } })
  })

  it('re-renders useSyncExternalStore consumers and activates epoch effects in both follow and pinned modes', () => {
    const store = new InspectorStore({ storage: null })
    store.setScope({ workspaceId: 'ws_1', sessionId: 'se_react' })
    store.openInspectorTab('changes')

    const seenEpochs: number[] = []
    const effectEpochs: number[] = []

    function Probe() {
      const state = useSyncExternalStore(store.subscribe, store.getState)
      const evidenceEpoch = store.getEvidenceEpoch()
      const prevEpochRef = useRef(evidenceEpoch)
      seenEpochs.push(evidenceEpoch)

      useEffect(() => {
        if (prevEpochRef.current === evidenceEpoch) return
        prevEpochRef.current = evidenceEpoch
        effectEpochs.push(evidenceEpoch)
      }, [evidenceEpoch])

      return createElement('div', {
        'data-epoch': String(evidenceEpoch),
        'data-tab': state.activeTab ?? '',
        'data-pinned': String(Boolean(state.targets.changes)),
      })
    }

    const container = document.createElement('div')
    document.body.appendChild(container)
    const root = createRoot(container)
    roots.push({ root, container })

    act(() => {
      root.render(createElement(Probe))
    })

    const node = container.firstElementChild as HTMLElement
    expect(node.dataset.epoch).toBe('0')
    expect(node.dataset.pinned).toBe('false')
    expect(effectEpochs).toEqual([])

    // Default follow mode: conflict -> click return-to-latest -> must re-render and fire epoch effect
    act(() => {
      store.clearEvidenceTargets()
    })

    expect(node.dataset.epoch).toBe('1')
    expect(node.dataset.pinned).toBe('false')
    expect(effectEpochs).toEqual([1])

    // Second return-to-latest in follow mode still re-renders and fires epoch effect
    act(() => {
      store.clearEvidenceTargets()
    })

    expect(node.dataset.epoch).toBe('2')
    expect(effectEpochs).toEqual([1, 2])

    // Pinned mode still clears target, re-renders, and fires epoch effect
    act(() => {
      store.openInspectorTab('changes', { taskRunId: 'task_9' })
    })
    expect(node.dataset.pinned).toBe('true')

    act(() => {
      store.clearEvidenceTargets()
    })
    expect(node.dataset.pinned).toBe('false')
    expect(node.dataset.epoch).toBe('3')
    expect(effectEpochs).toEqual([1, 2, 3])
    expect(seenEpochs[seenEpochs.length - 1]).toBe(3)
  })
})
