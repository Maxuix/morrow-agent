// @vitest-environment jsdom
import { useRef } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act, fireEvent, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { InspectorStore, type InspectorScope } from '../../state/inspector'
import { inspectorResources } from '../../state/inspectorResources'
import { ChatInspector } from './ChatInspector'

const scope: InspectorScope = { workspaceId: 'ws_1', sessionId: 'se_1' }

function Harness({ store }: { store: InspectorStore }) {
  const toggleRef = useRef<HTMLButtonElement>(null)
  return (
    <>
      <button ref={toggleRef} onClick={() => store.toggleVisible()}>面板显隐</button>
      <ChatInspector store={store} returnFocusRef={toggleRef} />
    </>
  )
}

describe('ChatInspector', () => {
  let container: HTMLDivElement
  let root: Root
  let store: InspectorStore

  beforeEach(() => {
    sessionStorage.clear()
    store = new InspectorStore()
    store.setScope(scope)
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
    act(() => {
      root.render(<Harness store={store} />)
    })
  })

  afterEach(() => {
    act(() => {
      root.unmount()
    })
    container.remove()
  })

  const aside = () => container.querySelector('aside') as HTMLElement

  it('stays hidden by default in a new session and shows six cards when revealed', () => {
    expect(aside().hidden).toBe(true)
    act(() => store.setVisible(true))
    expect(aside().hidden).toBe(false)
    const cards = container.querySelectorAll('.inspector-empty-card')
    expect(cards).toHaveLength(7)
    expect(screen.getByRole('button', { name: /学习审阅/ })).toBeDefined()
  })

  it('opens a tab from an empty-state card and focuses it', async () => {
    const user = userEvent.setup()
    act(() => store.setVisible(true))
    await user.click(screen.getByRole('button', { name: /终端输出/ }))
    expect(store.getState().activeTab).toBe('terminal')
    expect(container.querySelector('[data-inspector-kind="terminal"]')).not.toBeNull()
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '终端输出' }))
  })

  it('keeps every opened tab panel mounted with hidden/inert on the inactive ones', () => {
    act(() => {
      store.openInspectorTab('context')
      store.openInspectorTab('learning')
    })
    const panels = container.querySelectorAll('[role="tabpanel"]')
    expect(panels).toHaveLength(2)
    const contextPanel = container.querySelector('[data-inspector-kind="context"]')!.closest('[role="tabpanel"]') as HTMLElement
    const learningPanel = container.querySelector('[data-inspector-kind="learning"]')!.closest('[role="tabpanel"]') as HTMLElement
    expect(contextPanel.hidden).toBe(true)
    expect(contextPanel.getAttribute('inert')).not.toBeNull()
    expect(learningPanel.hidden).toBe(false)
    expect(learningPanel.getAttribute('inert')).toBeNull()

    act(() => store.activateTab('context'))
    expect(contextPanel.hidden).toBe(false)
    expect(learningPanel.hidden).toBe(true)
  })

  it('keeps the panel open with the empty state after the last tab closes', () => {
    act(() => {
      store.openInspectorTab('context')
      store.closeTab('context')
    })
    expect(aside().hidden).toBe(false)
    expect(container.querySelectorAll('.inspector-empty-card')).toHaveLength(7)
    expect(store.getState().activeTab).toBeNull()
  })

  it('returns focus to the trigger button when hidden from inside the panel', async () => {
    const user = userEvent.setup()
    act(() => store.openInspectorTab('context'))
    expect(aside().contains(document.activeElement)).toBe(true)
    const toggle = screen.getByRole('button', { name: '面板显隐' })
    await user.click(toggle)
    expect(aside().hidden).toBe(true)
    expect(document.activeElement).toBe(toggle)
  })

  it('surfaces a storage-corruption notice without blocking the shell', () => {
    sessionStorage.setItem('morrow.inspector.v1.ws_1.se_1', '{oops')
    const corrupt = new InspectorStore()
    act(() => {
      corrupt.setScope(scope)
      root.render(<Harness store={corrupt} />)
    })
    expect(screen.getByRole('status', { hidden: true }).textContent).toContain('损坏')
    act(() => corrupt.setVisible(true))
    expect(container.querySelectorAll('.inspector-empty-card')).toHaveLength(7)
  })

  it('ignores shortcut when foreground is false and cleans up drag listeners and body styles (M08-03/06)', () => {
    const writes: string[] = []
    const scopedStorage = {
      getItem: (k: string) => sessionStorage.getItem(k),
      setItem: (k: string, v: string) => { writes.push(v); sessionStorage.setItem(k, v) },
    }
    const dragStore = new InspectorStore({ storage: scopedStorage })
    dragStore.setScope(scope)
    act(() => {
      dragStore.openInspectorTab('context')
      root.render(<ChatInspector store={dragStore} foreground={false} bodyProps={{ workspaceId: scope.workspaceId, sessionId: scope.sessionId }} />)
    })
    writes.length = 0

    // Shortcut on non-chat page (foreground=false) must keep panel visible and not intercept
    const keyEv = new KeyboardEvent('keydown', {
      code: 'KeyB',
      ...(navigator.userAgent.toUpperCase().includes('MAC') ? { altKey: true, metaKey: true } : { ctrlKey: true, altKey: true }),
      bubbles: true,
      cancelable: true,
    })
    window.dispatchEvent(keyEv)
    expect(dragStore.getState().visible).toBe(true)
    expect(keyEv.defaultPrevented).toBe(false)

    // Switch back to foreground=true and drag resizer
    act(() => {
      root.render(<ChatInspector store={dragStore} foreground={true} bodyProps={{ workspaceId: scope.workspaceId, sessionId: scope.sessionId }} />)
    })
    const resizer = screen.getByRole('separator', { name: '拖拽调整面板宽度' })
    const startWrites = writes.length
    fireEvent.pointerDown(resizer, { button: 0, clientX: 500, pointerId: 1 })
    expect(document.body.style.cursor).toBe('col-resize')
    fireEvent(window, new MouseEvent('pointermove', { clientX: 460 }) as unknown as PointerEvent)
    fireEvent(window, new MouseEvent('pointermove', { clientX: 430 }) as unknown as PointerEvent)
    // Zero storage writes during drag moves
    expect(writes.length).toBe(startWrites)
    expect(dragStore.getState().width).toBe(470)

    fireEvent(window, new MouseEvent('pointerup', { clientX: 420 }) as unknown as PointerEvent)
    expect(writes.length).toBe(startWrites + 1)
    expect(dragStore.getState().width).toBe(480)
    expect(document.body.style.cursor).toBe('')
    expect(document.body.style.userSelect).toBe('')

    // Keyboard resize + double-click reset keep working
    fireEvent.keyDown(resizer, { key: 'ArrowLeft', shiftKey: true })
    expect(dragStore.getState().width).toBe(530)
    fireEvent.keyDown(resizer, { key: 'Home' })
    expect(dragStore.getState().width).toBe(280)
    fireEvent.keyDown(resizer, { key: 'End' })
    expect(dragStore.getState().width).toBeGreaterThanOrEqual(480)
    fireEvent.keyDown(resizer, { key: 'Enter' })
    expect(dragStore.getState().width).toBe(400)
    fireEvent.keyDown(resizer, { key: 'ArrowLeft' })
    expect(dragStore.getState().width).toBe(410)
    fireEvent.doubleClick(resizer)
    expect(dragStore.getState().width).toBe(400)

    // Unmount mid-drag cleans up global listeners and body styles
    const addSpy = vi.spyOn(window, 'removeEventListener')
    fireEvent.pointerDown(resizer, { button: 0, clientX: 500, pointerId: 2 })
    expect(document.body.style.cursor).toBe('col-resize')
    act(() => root.unmount())
    expect(document.body.style.cursor).toBe('')
    expect(document.body.style.userSelect).toBe('')
    addSpy.mockRestore()
  })

  it('switches cleanly at 880 vs 881/882 px with compact back button focus restore (M08-03/04)', async () => {
    let measure: ResizeObserverCallback | undefined
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: ResizeObserverCallback) { measure = cb }
      observe() {}
      disconnect() {}
    })
    try {
      const s = new InspectorStore()
      s.setScope(scope)
      act(() => {
        s.openInspectorTab('context')
        root.render(<Harness store={s} />)
      })
      const parent = aside().parentElement!
      Object.defineProperty(parent, 'clientWidth', { configurable: true, get: () => 880 })
      act(() => measure?.([], {} as ResizeObserver))
      expect(aside().dataset.layoutMode).toBe('compact')
      const back = screen.getByRole('button', { name: '← 返回对话' })
      back.focus()
      await userEvent.setup().click(back)
      expect(s.getState().visible).toBe(false)
      expect(document.activeElement).toBe(screen.getByRole('button', { name: '面板显隐' }))

      act(() => s.setVisible(true))
      Object.defineProperty(parent, 'clientWidth', { configurable: true, get: () => 881 })
      act(() => measure?.([], {} as ResizeObserver))
      expect(aside().dataset.layoutMode).toBe('regular')
      Object.defineProperty(parent, 'clientWidth', { configurable: true, get: () => 882 })
      act(() => measure?.([], {} as ResizeObserver))
      expect(aside().dataset.layoutMode).toBe('regular')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('re-invalidates mutable evidence when connection transitions to live (M08-01)', () => {
    const s = new InspectorStore()
    s.setScope(scope)
    let reads = 0
    const loader = async () => {
      reads += 1
      return { value: reads }
    }
    const key = JSON.stringify(['task-artifacts', scope.workspaceId, scope.sessionId, 'follow'])
    const unsub = inspectorResources.subscribe(key, () => {})
    const unretain = inspectorResources.retainActive(key, loader)
    act(() => {
      s.openInspectorTab('context')
      root.render(<ChatInspector store={s} bodyProps={{ workspaceId: scope.workspaceId, sessionId: scope.sessionId, connection: 'reconnecting' }} />)
    })
    const before = inspectorResources.readMeta(key)
    act(() => {
      root.render(<ChatInspector store={s} bodyProps={{ workspaceId: scope.workspaceId, sessionId: scope.sessionId, connection: 'live' }} />)
    })
    expect(inspectorResources.readMeta(key).generation).toBeGreaterThan(before.generation)
    unretain()
    unsub()
  })

  it('switches among all seven opened tabs via switcher menu without creating duplicate tabs (04.1)', async () => {
    const user = userEvent.setup()
    const s = new InspectorStore()
    s.setScope(scope)
    act(() => {
      for (const kind of ['context', 'workflow', 'artifacts', 'terminal', 'learning', 'file', 'changes'] as const) {
        s.openInspectorTab(kind)
      }
      root.render(<Harness store={s} />)
    })
    expect(screen.getAllByRole('tab')).toHaveLength(7)
    await user.click(screen.getByRole('button', { name: '切换面板' }))
    await user.click(screen.getByRole('menuitem', { name: /上下文/ }))
    expect(screen.getAllByRole('tab')).toHaveLength(7)
    expect(s.getState().activeTab).toBe('context')
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '上下文' }))
  })

  it('does not hijack focus on session switch, background updates, already-closed panel, or desktop blur', () => {
    const toggleRef = { current: null as HTMLButtonElement | null }
    const otherTarget = document.createElement('button')
    otherTarget.textContent = '外部按钮'
    document.body.appendChild(otherTarget)

    const s = new InspectorStore()
    s.setScope(scope)
    sessionStorage.setItem(
      'morrow.inspector.v1.ws_1.se_2',
      JSON.stringify({ version: 1, visible: true, size: 'normal', tabs: ['context'], activeTab: 'context', targets: {} }),
    )
    act(() => {
      root.render(
        <>
          <button ref={el => { toggleRef.current = el }}>面板显隐</button>
          <ChatInspector store={s} foreground={true} returnFocusRef={toggleRef} bodyProps={{ workspaceId: 'ws_1', sessionId: 'se_1' }} />
        </>,
      )
    })

    // 1. Already closed -> setVisible(false) / background evidence updates do not move focus
    otherTarget.focus()
    act(() => {
      s.setVisible(false)
      root.render(
        <>
          <button ref={el => { toggleRef.current = el }}>面板显隐</button>
          <ChatInspector store={s} foreground={true} returnFocusRef={toggleRef} bodyProps={{ workspaceId: 'ws_1', sessionId: 'se_1', evidenceVersion: 'v2' }} />
        </>,
      )
    })
    expect(document.activeElement).toBe(otherTarget)

    // 2. Session switch to se_2 (which had visible: true in storage) must NOT steal focus from current focus
    act(() => {
      s.setScope({ workspaceId: 'ws_1', sessionId: 'se_2' })
      root.render(
        <>
          <button ref={el => { toggleRef.current = el }}>面板显隐</button>
          <ChatInspector store={s} foreground={true} returnFocusRef={toggleRef} bodyProps={{ workspaceId: 'ws_1', sessionId: 'se_2' }} />
        </>,
      )
    })
    expect(document.activeElement).toBe(otherTarget)

    // 3. Backgrounded (foreground=false) close must NOT steal focus
    act(() => {
      root.render(
        <>
          <button ref={el => { toggleRef.current = el }}>面板显隐</button>
          <ChatInspector store={s} foreground={false} returnFocusRef={toggleRef} bodyProps={{ workspaceId: 'ws_1', sessionId: 'se_2' }} />
        </>,
      )
    })
    act(() => s.setVisible(false))
    expect(document.activeElement).toBe(otherTarget)

    // 4. Switching back to visible session se_1 with visible=false while focus is on otherTarget stays put
    act(() => {
      s.setScope(scope)
      root.render(
        <>
          <button ref={el => { toggleRef.current = el }}>面板显隐</button>
          <ChatInspector store={s} foreground={true} returnFocusRef={toggleRef} bodyProps={{ workspaceId: 'ws_1', sessionId: 'se_1' }} />
        </>,
      )
    })
    expect(document.activeElement).toBe(otherTarget)

    otherTarget.remove()
  })
})
