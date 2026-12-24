import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type MutableRefObject, type ReactNode, type RefObject } from 'react'
import type { InspectorStore } from '../../state/inspector'
import { ChatInspector, type InspectorOpener } from './ChatInspector'
import type { InspectorLayout } from './layout'
import type { InspectorBodyExtras } from './InspectorBodyProps'

const scopeKeyOf = (workspaceId?: string | null, sessionId?: string | null) =>
  workspaceId && sessionId ? `${workspaceId}\0${sessionId}` : ''

type PendingCapture = (
  | { kind: 'trigger'; element: HTMLElement }
  | { kind: 'toggle'; closing: boolean }
) & {
  nativeEvent: Event
  wasDispatching: boolean
  timerId: number
}

/**
 * 聊天双栏容器（2.5 紧凑模式）：桌面模式下聊天正文与右侧面板并排；容器宽度
 * 低于 ./layout 的临界值且面板可见时，面板在主内容区「替换」聊天正文（不是
 * 全屏遮罩）——正文保持挂载并置 hidden/inert，不卸载、不取消运行、草稿与
 * 滚动位置不丢；面板的「返回对话」收起面板后正文原样恢复。布局模式只来自
 * 容器宽度探测，不写入持久化状态，也不触碰浏览器 fullscreen。
 *
 * `center` 为渲染函数以便正文头部（宽度切换按钮 title）拿到布局信息。
 */
export function ChatColumns({ store, returnFocusRef, fallbackFocusRef, centerRef, center, bodyProps, foreground = true }: {
  store: InspectorStore
  returnFocusRef?: RefObject<HTMLElement | null>
  fallbackFocusRef?: RefObject<HTMLElement | null>
  centerRef?: RefObject<HTMLDivElement | null>
  center: (layout: InspectorLayout | null) => ReactNode
  bodyProps?: InspectorBodyExtras
  foreground?: boolean
}) {
  const visible = useSyncExternalStore(store.subscribe, store.getState).visible
  const [layout, setLayout] = useState<InspectorLayout | null>(null)
  const localCenterRef = useRef<HTMLDivElement | null>(null)
  const openerRef = useRef<InspectorOpener | null>(null)
  const pendingCaptureRef = useRef<PendingCapture | null>(null)
  const closeReasonRef = useRef<'toggle' | 'other' | null>(null)
  const scopeKey = scopeKeyOf(bodyProps?.workspaceId, bodyProps?.sessionId)

  const assignCenterRef = useCallback((node: HTMLDivElement | null) => {
    localCenterRef.current = node
    if (centerRef) {
      ;(centerRef as MutableRefObject<HTMLDivElement | null>).current = node
    }
  }, [centerRef])

  const clearPendingCapture = useCallback((expected?: PendingCapture | Event) => {
    const current = pendingCaptureRef.current
    if (!current) return
    if (expected && current !== expected && current.nativeEvent !== expected) return
    window.clearTimeout(current.timerId)
    pendingCaptureRef.current = null
  }, [])

  useEffect(() => {
    openerRef.current = null
    clearPendingCapture()
    closeReasonRef.current = null
    let prevVisible = store.getState().visible
    let prevStoreScope = store.getScope()
    let prevStoreScopeKey = scopeKeyOf(prevStoreScope?.workspaceId, prevStoreScope?.sessionId)
    const unsubscribe = store.subscribe(() => {
      const nextVisible = store.getState().visible
      const nextStoreScope = store.getScope()
      const nextStoreScopeKey = scopeKeyOf(nextStoreScope?.workspaceId, nextStoreScope?.sessionId)
      if (nextStoreScopeKey !== prevStoreScopeKey) {
        openerRef.current = null
        clearPendingCapture()
        closeReasonRef.current = null
      } else {
        const rawPending = pendingCaptureRef.current
        if (nextVisible || prevVisible) clearPendingCapture()
        const pending =
          rawPending && (!rawPending.wasDispatching || rawPending.nativeEvent.eventPhase !== 0)
            ? rawPending
            : null
        if (!prevVisible && nextVisible) {
          openerRef.current = pending?.kind === 'trigger'
            ? { kind: 'trigger', element: pending.element, scopeKey, storeScopeKey: nextStoreScopeKey }
            : { kind: 'toggle', scopeKey, storeScopeKey: nextStoreScopeKey }
        } else if (nextVisible && pending?.kind === 'trigger') {
          openerRef.current = { kind: 'trigger', element: pending.element, scopeKey, storeScopeKey: nextStoreScopeKey }
        }
        if (prevVisible && !nextVisible) {
          closeReasonRef.current = pending?.kind === 'toggle' && pending.closing ? 'toggle' : 'other'
        }
      }
      prevVisible = nextVisible
      prevStoreScopeKey = nextStoreScopeKey
    })
    return () => {
      unsubscribe()
      clearPendingCapture()
    }
  }, [store, scopeKey, clearPendingCapture])

  const captureTrigger = (target: HTMLElement | null, nativeEvent: Event) => {
    if (!target) return
    clearPendingCapture()
    const toggleEl = returnFocusRef?.current ?? null
    const isToggle = Boolean(toggleEl && (target === toggleEl || toggleEl.contains(target)))
    const capture: PendingCapture = {
      ...(isToggle
        ? { kind: 'toggle', closing: store.getState().visible }
        : { kind: 'trigger', element: target }),
      nativeEvent,
      wasDispatching: nativeEvent.eventPhase !== 0,
      timerId: 0,
    }
    capture.timerId = window.setTimeout(() => {
      clearPendingCapture(capture)
    }, 0)
    pendingCaptureRef.current = capture
  }

  const handleLayout = useCallback((next: InspectorLayout | null) => {
    setLayout(current => {
      if (current === next) return current
      if (current !== null && next !== null && current.mode === next.mode && current.width === next.width) return current
      return next
    })
  }, [])
  // 面板隐藏时不进入紧凑替换：聊天正文始终占满可用宽度。
  const compact = layout?.mode === 'compact' && visible
  // 紧凑替换隐藏聊天区时，面板接管同一运行的暂停/继续/取消控制；桌面并排仍由聊天区去重。
  const inspectorBodyProps =
    compact && bodyProps !== undefined ? { ...bodyProps, composerRunIds: undefined } : bodyProps
  return (
    <>
      <div
        ref={assignCenterRef}
        className="chat-center"
        data-layout-mode={compact ? 'compact' : 'regular'}
        hidden={compact}
        inert={compact}
        onClickCapture={event => {
          const target = (event.target as Element | null)?.closest<HTMLElement>('button, a[href], [role="button"]') ?? null
          captureTrigger(target, event.nativeEvent)
        }}
        onClick={event => {
          clearPendingCapture(event.nativeEvent)
        }}
        onKeyDownCapture={event => {
          if (event.key !== 'Enter' && event.key !== ' ') return
          const target = (event.target as Element | null)?.closest<HTMLElement>('[role="button"]:not(button):not(a)') ?? null
          captureTrigger(target, event.nativeEvent)
        }}
        onKeyDown={event => {
          clearPendingCapture(event.nativeEvent)
        }}
      >
        {center(layout)}
      </div>
      <ChatInspector
        store={store}
        foreground={foreground}
        returnFocusRef={returnFocusRef}
        fallbackFocusRef={fallbackFocusRef}
        openerRef={openerRef}
        openerContainerRef={localCenterRef}
        closeReasonRef={closeReasonRef}
        onLayoutChange={handleLayout}
        bodyProps={inspectorBodyProps}
      />
    </>
  )
}
