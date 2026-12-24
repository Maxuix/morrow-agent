import { retryableLazy } from "../../components/retryableLazy"
import {
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ComponentType,
  type RefObject,
} from 'react'
import { isEvidenceTab, type InspectorKind, type InspectorStore } from '../../state/inspector'
import { inspectorResources } from '../../state/inspectorResources'
import {
  CHAT_MIN_WIDTH,
  INSPECTOR_DEFAULT_WIDTH,
  INSPECTOR_DIVIDER,
  INSPECTOR_MIN_WIDTH,
  inspectorLayout,
  type InspectorLayout,
} from './layout'
import { hasExclusiveOverlay, installInspectorShortcut } from './shortcut'
import { InspectorTabBar, inspectorPanelId, inspectorTabId } from './InspectorTabBar'
import { InspectorEmptyState } from './InspectorEmptyState'
import { ContextInspector } from './ContextInspector'
import { TaskArtifactsInspector } from './TaskArtifactsInspector'
import { TerminalOutputInspector } from './TerminalOutputInspector'
import { LearningReviewInspector } from './LearningReviewInspector'
import { FileInspector } from './FileInspector'
import type { InspectorBodyExtras, InspectorBodyProps } from './InspectorBodyProps'

const PlanWorkflowInspector = retryableLazy(() =>
  import('./PlanWorkflowInspector').then((module) => ({ default: module.PlanWorkflowInspector })),
)

const ChangesInspector = retryableLazy(() => import('./ChangesInspector').then(module => ({default: module.ChangesInspector})))

const INSPECTOR_BODIES: Record<InspectorKind, ComponentType<InspectorBodyProps>> = {
  context: ContextInspector,
  workflow: PlanWorkflowInspector,
  artifacts: TaskArtifactsInspector,
  changes: ChangesInspector,
  terminal: TerminalOutputInspector,
  learning: LearningReviewInspector,
  file: FileInspector,
}

const MUTABLE_KINDS = ['task-artifacts', 'context', 'learning'] as const
const RESTORED_KINDS = ['task-artifacts', 'context', 'learning', 'workspace-file-content'] as const
const matchResources = (k: string, kinds: readonly string[], ws?: string, sid?: string) =>
  Boolean(ws && sid && kinds.some(kind => k.startsWith(JSON.stringify([kind, ws, sid]).slice(0, -1))))

export type InspectorOpener =
  | { kind: 'trigger'; element: HTMLElement; scopeKey: string; storeScopeKey: string }
  | { kind: 'toggle'; scopeKey: string; storeScopeKey: string }

function scopePairKey(workspaceId?: string | null, sessionId?: string | null): string {
  return workspaceId && sessionId ? `${workspaceId}\0${sessionId}` : ''
}

function isFocusableTarget(
  element: HTMLElement | null | undefined,
  container?: HTMLElement | null,
): element is HTMLElement {
  if (!element || !element.isConnected) return false
  if (container && !container.contains(element)) return false
  if ((element as HTMLButtonElement | HTMLTextAreaElement).disabled) return false
  if (element.getAttribute('aria-disabled') === 'true') return false
  if (element.closest('[hidden], [inert]')) return false
  const closedDetails = element.closest('details:not([open])')
  if (closedDetails && !element.closest('summary')) return false
  return true
}

/**
 * Inspector 外壳容器：TabBar + 加号 + 活动标签正文。所有已打开标签的正文
 * 保持挂载，非活动面板用 hidden/inert（不能只透明化），显隐面板也不卸载，
 * 因此显示/隐藏/切换不会重建任何运行 store。面板本身隐藏时同样 hidden/inert，
 * 键盘与屏幕阅读器不可进入。
 *
 * 焦点规则：显式打开（显隐切换、首次从空状态/加号打开、切换激活标签）后聚焦
 * 目标标签；隐藏后优先回到触发打开的原结果按钮，原按钮不可用时退回会话输入框，
 * 由开关打开或无原触发器时回到触发按钮（returnFocusRef）。后台状态更新与切会话
 * 不会抢焦点。
 */
export function ChatInspector({
  store,
  foreground = true,
  returnFocusRef,
  fallbackFocusRef,
  openerRef,
  openerContainerRef,
  closeReasonRef,
  onLayoutChange,
  bodyProps,
}: {
  store: InspectorStore
  foreground?: boolean
  returnFocusRef?: RefObject<HTMLElement | null>
  fallbackFocusRef?: RefObject<HTMLElement | null>
  openerRef?: RefObject<InspectorOpener | null>
  openerContainerRef?: RefObject<HTMLElement | null>
  closeReasonRef?: RefObject<'toggle' | 'other' | null>
  /** 容器宽度驱动的布局（桌面/紧凑）；卸载或无法探测时收到 null。 */
  onLayoutChange?: (layout: InspectorLayout | null) => void
  bodyProps?: InspectorBodyExtras
}) {
  const state = useSyncExternalStore(store.subscribe, store.getState)
  const evidenceEpoch = store.getEvidenceEpoch()
  const workspaceId = bodyProps?.workspaceId
  const sessionId = bodyProps?.sessionId
  const scopeKey = scopePairKey(workspaceId, sessionId)
  const storeScope = store.getScope()
  const storeScopeKey = scopePairKey(storeScope?.workspaceId, storeScope?.sessionId)
  const rootRef = useRef<HTMLElement>(null)
  const previous = useRef({ visible: state.visible, activeTab: state.activeTab, scopeKey, storeScopeKey })
  const [parentWidth, setParentWidth] = useState<number | null>(null)
  const [isDragging, setIsDragging] = useState(false)
  const dragCleanupRef = useRef<((mode?: 'cancel') => void) | null>(null)
  const focusWithinRef = useRef(false)
  const panelActive = foreground && state.visible
  const trackRef = useRef({ active: panelActive, had: panelActive, ver: bodyProps?.evidenceVersion, conn: bodyProps?.connection })
  const maxWidth = () => Math.max(INSPECTOR_MIN_WIDTH, ((rootRef.current?.parentElement?.clientWidth || 0) || window.innerWidth) - CHAT_MIN_WIDTH - INSPECTOR_DIVIDER)

  useEffect(() => {
    if (!foreground) return
    return installInspectorShortcut(store, undefined, () => !hasExclusiveOverlay())
  }, [foreground, store])

  useEffect(() => {
    if (!foreground || !state.visible) dragCleanupRef.current?.('cancel')
    return () => dragCleanupRef.current?.('cancel')
  }, [foreground, state.visible, scopeKey])

  // 容器宽度探测：结合手动拖拽自定义宽度，受聊天最小宽度约束；断点逻辑
  // 集中在 ./layout。紧凑模式下 ChatColumns 用面板替换聊天正文（保活
  // hidden/inert），下面的「返回对话」按钮收起面板即回到聊天。
  useEffect(() => {
    if (!state.visible || !foreground) return
    const parent = rootRef.current?.parentElement
    if (!parent || typeof ResizeObserver === 'undefined') {
      setParentWidth(null)
      onLayoutChange?.(null)
      return
    }
    const measure = () => {
      setParentWidth(parent.clientWidth)
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(parent)
    return () => {
      observer.disconnect()
      setParentWidth(null)
      onLayoutChange?.(null)
    }
  }, [foreground, onLayoutChange, state.visible])

  const layout = useMemo(() => {
    if (!state.visible || parentWidth === null) return null
    return inspectorLayout(parentWidth, state.size, state.width)
  }, [parentWidth, state.visible, state.size, state.width])

  useEffect(() => {
    onLayoutChange?.(layout)
  }, [layout, onLayoutChange])

  useEffect(() => {
    const prev = trackRef.current
    const verChanged = prev.ver !== bodyProps?.evidenceVersion
    const reconnected = prev.conn !== undefined && prev.conn !== 'live' && bodyProps?.connection === 'live'
    const becameActive = panelActive && !prev.active && prev.had
    trackRef.current = { active: panelActive, had: prev.had || panelActive, ver: bodyProps?.evidenceVersion, conn: bodyProps?.connection }
    if (becameActive || verChanged || reconnected) {
      inspectorResources.invalidateMatching(k => matchResources(k, MUTABLE_KINDS, workspaceId, sessionId), { reloadIfActive: panelActive })
    }
  }, [panelActive, bodyProps?.evidenceVersion, bodyProps?.connection, workspaceId, sessionId])

  useEffect(() => {
    if (!workspaceId || !sessionId) return
    const onRestored = (event: Event) => {
      const detail = (event as CustomEvent<{ workspaceId?: string; sessionId?: string; paths?: string[] }>).detail
      if (detail?.workspaceId !== workspaceId || detail?.sessionId !== sessionId) return
      inspectorResources.invalidateMatching(k => matchResources(k, RESTORED_KINDS, workspaceId, sessionId), { reloadIfActive: panelActive })
      if (detail.paths?.length) void bodyProps?.fileBuffers?.refreshScope({ workspaceId, sessionId }, detail.paths)
    }
    window.addEventListener('morrow:workspace-restored', onRestored)
    return () => window.removeEventListener('morrow:workspace-restored', onRestored)
  }, [bodyProps?.fileBuffers, panelActive, sessionId, workspaceId])

  useEffect(() => {
    if (!state.visible) return
    const root = rootRef.current
    const trackIn = (ev: FocusEvent) => {
      focusWithinRef.current = Boolean(root?.contains(ev.target as Node))
    }
    const trackOut = (ev: FocusEvent) => {
      const next = ev.relatedTarget as Node | null
      if (next) {
        if (!root?.contains(next)) focusWithinRef.current = false
        return
      }
      queueMicrotask(() => {
        if (root && !root.hidden && !root.contains(document.activeElement)) {
          focusWithinRef.current = false
        }
      })
    }
    document.addEventListener('focusin', trackIn)
    root?.addEventListener('focusout', trackOut)
    return () => {
      document.removeEventListener('focusin', trackIn)
      root?.removeEventListener('focusout', trackOut)
    }
  }, [state.visible])

  useEffect(() => {
    const root = rootRef.current
    const was = previous.current
    previous.current = { visible: state.visible, activeTab: state.activeTab, scopeKey, storeScopeKey }
    const scopeChanged = was.scopeKey !== scopeKey || was.storeScopeKey !== storeScopeKey
    if (!root) return
    if (scopeChanged) {
      focusWithinRef.current = false
      if (openerRef) openerRef.current = null
      if (closeReasonRef) closeReasonRef.current = null
      return
    }
    if (!state.visible) {
      const opener = openerRef?.current ?? null
      const closeReason = closeReasonRef?.current ?? null
      if (openerRef) openerRef.current = null
      if (closeReasonRef) closeReasonRef.current = null
      const hadFocus = root.contains(document.activeElement) || focusWithinRef.current
      focusWithinRef.current = false
      if (!foreground || !was.visible || !hadFocus) return
      if (closeReason === 'toggle' || (returnFocusRef?.current && document.activeElement === returnFocusRef.current)) {
        if (isFocusableTarget(returnFocusRef?.current)) returnFocusRef.current.focus()
        return
      }
      if (opener?.kind === 'trigger' && opener.scopeKey === scopeKey && opener.storeScopeKey === storeScopeKey) {
        if (isFocusableTarget(opener.element, openerContainerRef?.current)) {
          opener.element.focus()
        } else if (isFocusableTarget(fallbackFocusRef?.current, openerContainerRef?.current)) {
          fallbackFocusRef.current.focus()
        } else if (isFocusableTarget(returnFocusRef?.current)) {
          returnFocusRef.current.focus()
        }
        return
      }
      if (isFocusableTarget(returnFocusRef?.current)) {
        returnFocusRef.current.focus()
      }
      return
    }
    if (foreground && state.activeTab !== null && (!was.visible || was.activeTab !== state.activeTab)) {
      const tab = root.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')
      if (tab) {
        tab.focus()
        if (typeof tab.scrollIntoView === 'function') {
          tab.scrollIntoView({ block: 'nearest', inline: 'nearest' })
        }
      }
    }
  }, [
    foreground,
    state.visible,
    state.activeTab,
    scopeKey,
    storeScopeKey,
    returnFocusRef,
    fallbackFocusRef,
    openerRef,
    openerContainerRef,
    closeReasonRef,
  ])

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    e.preventDefault()
    dragCleanupRef.current?.('cancel')
    const el = e.currentTarget, pid = e.pointerId, startX = e.clientX
    const rectW = rootRef.current?.getBoundingClientRect().width
    const startW = (rectW && rectW > 0 ? rectW : undefined) ?? (layout?.width ?? state.width ?? INSPECTOR_DEFAULT_WIDTH)
    const maxAllowed = maxWidth()
    const clamp = (raw: number) => Math.round(Math.min(maxAllowed, Math.max(INSPECTOR_MIN_WIDTH, raw)))
    const dragScope = store.getScope() ?? (workspaceId && sessionId ? { workspaceId, sessionId } : null)
    const prevCursor = document.body.style.cursor, prevSelect = document.body.style.userSelect
    let lastW = clamp(startW), done = false
    const ac = new AbortController()
    setIsDragging(true)
    try { el.setPointerCapture?.(pid) } catch {}
    const cleanup = (mode: 'commit' | 'cancel' = 'cancel', finalX?: number) => {
      if (done) return
      done = true
      if (dragCleanupRef.current === cleanup) dragCleanupRef.current = null
      ac.abort()
      setIsDragging(false)
      try { el.releasePointerCapture?.(pid) } catch {}
      document.body.style.cursor = prevCursor
      document.body.style.userSelect = prevSelect
      if (mode === 'commit') store.commitWidth(finalX !== undefined && Number.isFinite(finalX) ? clamp(startW + startX - finalX) : lastW, dragScope)
    }
    const cancel = () => { store.setWidthTransient(startW); cleanup('cancel') }
    dragCleanupRef.current = cleanup
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    window.addEventListener('pointermove', ev => { lastW = clamp(startW + startX - ev.clientX); store.setWidthTransient(lastW) }, { signal: ac.signal })
    window.addEventListener('pointerup', ev => cleanup('commit', ev.clientX), { signal: ac.signal })
    window.addEventListener('pointercancel', cancel, { signal: ac.signal })
    window.addEventListener('keydown', ev => { if (ev.key === 'Escape') { ev.preventDefault(); cancel() } }, { signal: ac.signal })
    window.addEventListener('bl' + 'ur', () => cleanup('cancel'), { signal: ac.signal })
  }

  const handleKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const currentWidth = layout?.width ?? state.width ?? INSPECTOR_DEFAULT_WIDTH
    const maxAllowed = maxWidth()
    const step = e.shiftKey ? 50 : 10

    if (e.key === 'ArrowLeft') {
      e.preventDefault()
      store.setWidth(Math.min(maxAllowed, currentWidth + step))
    } else if (e.key === 'ArrowRight') {
      e.preventDefault()
      store.setWidth(Math.max(INSPECTOR_MIN_WIDTH, currentWidth - step))
    } else if (e.key === 'Home') {
      e.preventDefault()
      store.setWidth(INSPECTOR_MIN_WIDTH)
    } else if (e.key === 'End') {
      e.preventDefault()
      store.setWidth(maxAllowed)
    } else if (e.key === 'Enter') {
      e.preventDefault()
      store.setWidth(INSPECTOR_DEFAULT_WIDTH)
    }
  }

  const warning = store.getStorageWarning()
  return (
    <aside ref={rootRef} className={`chat-inspector${state.size === 'expanded' ? ' is-expanded' : ''}`}
      style={layout ? { width: layout.width } : undefined}
      data-layout-mode={layout?.mode}
      aria-label="执行面板" hidden={!state.visible} inert={!state.visible}>
      {layout?.mode !== 'compact' && state.visible && (
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="拖拽调整面板宽度"
          aria-valuenow={layout?.width ?? INSPECTOR_DEFAULT_WIDTH}
          aria-valuemin={INSPECTOR_MIN_WIDTH}
          tabIndex={0}
          className={`inspector-resizer${isDragging ? ' is-dragging' : ''}`}
          onPointerDown={handlePointerDown}
          onDoubleClick={() => store.setWidth(INSPECTOR_DEFAULT_WIDTH)}
          onKeyDown={handleKeyDown}
        />
      )}
      {warning && <p role="status" className="inspector-storage-note">{warning}</p>}
      {layout?.mode === 'compact' && (
        <div className="inspector-compact-bar">
          <button type="button" className="editor-button" onClick={() => store.setVisible(false)}>← 返回对话</button>
        </div>
      )}
      <InspectorTabBar tabs={state.tabs} activeTab={state.activeTab}
        onActivate={kind => store.activateTab(kind)}
        onClose={kind => store.closeTab(kind)}
        onAdd={kind => store.openInspectorTab(kind)} />
      {state.tabs.length === 0 ? (
        <InspectorEmptyState onOpen={kind => store.openInspectorTab(kind)} />
      ) : (
        state.tabs.map(kind => {
          const Body = INSPECTOR_BODIES[kind]
          const selected = kind === state.activeTab
          const active = foreground && state.visible && selected
          return (
            <div key={kind} role="tabpanel" id={inspectorPanelId(kind)} aria-labelledby={inspectorTabId(kind)}
              tabIndex={0} className="inspector-panel" hidden={!selected} inert={!selected}
              style={kind === 'file' ? { padding: 0, overflow: 'hidden' } : undefined}>
              <Suspense fallback={<p className="p-4 text-sm text-secondary">正在打开工具…</p>}>
                <Body
                  {...bodyProps}
                  currentTaskRunId={isEvidenceTab(kind) ? undefined : bodyProps?.currentTaskRunId}
                  inspectorStore={store}
                  target={state.targets[kind]}
                  active={active}
                  evidenceEpoch={evidenceEpoch}
                />
              </Suspense>
            </div>
          )
        })
      )}
    </aside>
  )
}
