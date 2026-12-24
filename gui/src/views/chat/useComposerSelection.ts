import { type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { computeSelectionLayout, type SelectionLayout, type SelectionPanelKind } from '../lib/composerSelection'

export interface ComposerSelectionController {
  activePanel: SelectionPanelKind | null
  commandTrigger: 'plus' | 'slash' | null
  workflowTrigger: 'plus' | 'chip' | null
  commandDismissed: boolean
  layout: SelectionLayout
  isSheet: boolean
  regionId: string
  workspaceRef: RefObject<HTMLElement | null>
  headerRef: RefObject<HTMLElement | null>
  bottomRef: RefObject<HTMLDivElement | null>
  transcriptRef: RefObject<HTMLDivElement | null>
  slotRef: RefObject<HTMLDivElement | null>
  plusTriggerRef: RefObject<HTMLButtonElement | null>
  permissionTriggerRef: RefObject<HTMLButtonElement | null>
  modelTriggerRef: RefObject<HTMLButtonElement | null>
  workflowChipRef: RefObject<HTMLButtonElement | null>
  textareaRef: RefObject<HTMLTextAreaElement | null>
  open: (
    panel: SelectionPanelKind,
    options?: { commandTrigger?: 'plus' | 'slash'; workflowTrigger?: 'plus' | 'chip' },
  ) => void
  toggle: (panel: Exclude<SelectionPanelKind, 'command'>) => void
  close: (options?: { restoreFocus?: 'trigger' | 'textarea' | 'textarea-end' | false; dismissCommand?: boolean }) => void
  resetCommandDismissed: () => void
  handleTextareaClick: () => void
}

type PendingFocusRestore =
  | { kind: 'trigger'; panel: SelectionPanelKind; commandTrigger: 'plus' | 'slash' | null; workflowTrigger: 'plus' | 'chip' | null }
  | { kind: 'textarea'; toEnd?: boolean }

let nextRegionCounter = 0

export function useComposerSelection(options?: {
  externalTextareaRef?: RefObject<HTMLTextAreaElement | null>
  externalTranscriptRef?: RefObject<HTMLDivElement | null>
  followBottomRef?: RefObject<boolean>
}): ComposerSelectionController {
  const [regionId] = useState(() => `composer-selection-${++nextRegionCounter}`)
  const [activePanel, setActivePanel] = useState<SelectionPanelKind | null>(null)
  const [commandTrigger, setCommandTrigger] = useState<'plus' | 'slash' | null>(null)
  const [workflowTrigger, setWorkflowTrigger] = useState<'plus' | 'chip' | null>(null)
  const [commandDismissed, setCommandDismissed] = useState(false)
  const [layout, setLayout] = useState<SelectionLayout>({ mode: 'inline', maxPanelHeight: 360 })

  const workspaceRef = useRef<HTMLElement | null>(null)
  const headerRef = useRef<HTMLElement | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)
  const localTranscriptRef = useRef<HTMLDivElement | null>(null)
  const transcriptRef = options?.externalTranscriptRef ?? localTranscriptRef
  const slotRef = useRef<HTMLDivElement | null>(null)
  const plusTriggerRef = useRef<HTMLButtonElement | null>(null)
  const permissionTriggerRef = useRef<HTMLButtonElement | null>(null)
  const modelTriggerRef = useRef<HTMLButtonElement | null>(null)
  const workflowChipRef = useRef<HTMLButtonElement | null>(null)
  const localTextareaRef = useRef<HTMLTextAreaElement | null>(null)
  const textareaRef = options?.externalTextareaRef ?? localTextareaRef

  // Snapshot cursor & transcript scroll position before entering sheet mode.
  const savedCursorRef = useRef<{ start: number; end: number } | null>(null)
  const savedScrollTopRef = useRef<number | null>(null)
  const wasSheetRef = useRef(false)
  const pendingFocusRef = useRef<PendingFocusRestore | null>(null)

  const captureDraftState = useCallback(() => {
    const input = textareaRef.current
    if (input) {
      savedCursorRef.current = {
        start: input.selectionStart ?? input.value.length,
        end: input.selectionEnd ?? input.value.length,
      }
    }
    const transcript = transcriptRef.current
    if (transcript) {
      savedScrollTopRef.current = transcript.scrollTop
    }
  }, [textareaRef, transcriptRef])

  const restoreFocusToTrigger = useCallback(
    (panel: SelectionPanelKind, cmdTrigger: 'plus' | 'slash' | null, wfTrigger: 'plus' | 'chip' | null) => {
      if (panel === 'permission') permissionTriggerRef.current?.focus()
      else if (panel === 'model') modelTriggerRef.current?.focus()
      else if (panel === 'plus') plusTriggerRef.current?.focus()
      else if (panel === 'workflow') {
        const target = wfTrigger === 'chip' && workflowChipRef.current ? workflowChipRef.current : plusTriggerRef.current
        target?.focus()
      } else if (panel === 'command') {
        if (cmdTrigger === 'plus') plusTriggerRef.current?.focus()
        else textareaRef.current?.focus()
      }
    },
    [textareaRef],
  )

  const open = useCallback(
    (
      panel: SelectionPanelKind,
      openOptions?: { commandTrigger?: 'plus' | 'slash'; workflowTrigger?: 'plus' | 'chip' },
    ) => {
      if (activePanel === null) captureDraftState()
      pendingFocusRef.current = null
      setActivePanel(panel)
      if (panel === 'command') {
        setCommandTrigger(openOptions?.commandTrigger ?? 'plus')
        setCommandDismissed(false)
      } else {
        setCommandTrigger(null)
        setCommandDismissed(true)
      }
      if (panel === 'workflow') {
        setWorkflowTrigger(openOptions?.workflowTrigger ?? 'chip')
      } else {
        setWorkflowTrigger(null)
      }
    },
    [activePanel, captureDraftState],
  )

  const close = useCallback(
    (closeOptions?: { restoreFocus?: 'trigger' | 'textarea' | 'textarea-end' | false; dismissCommand?: boolean }) => {
      const closingPanel = activePanel
      const prevCommandTrigger = commandTrigger
      const prevWorkflowTrigger = workflowTrigger
      if (closeOptions?.restoreFocus === 'trigger' && closingPanel) {
        pendingFocusRef.current = {
          kind: 'trigger',
          panel: closingPanel,
          commandTrigger: prevCommandTrigger,
          workflowTrigger: prevWorkflowTrigger,
        }
      } else if (closeOptions?.restoreFocus === 'textarea' || closeOptions?.restoreFocus === 'textarea-end') {
        pendingFocusRef.current = { kind: 'textarea', toEnd: closeOptions.restoreFocus === 'textarea-end' }
      } else {
        pendingFocusRef.current = null
      }
      setActivePanel(null)
      setCommandTrigger(null)
      setWorkflowTrigger(null)
      if (closeOptions?.dismissCommand ?? closingPanel === 'command') {
        setCommandDismissed(true)
      }
    },
    [activePanel, commandTrigger, workflowTrigger],
  )

  const toggle = useCallback(
    (panel: Exclude<SelectionPanelKind, 'command'>) => {
      if (activePanel === panel) {
        close({ restoreFocus: 'trigger' })
      } else {
        open(panel, panel === 'workflow' ? { workflowTrigger: 'chip' } : undefined)
      }
    },
    [activePanel, close, open],
  )

  const resetCommandDismissed = useCallback(() => {
    setCommandDismissed(false)
  }, [])

  const handleTextareaClick = useCallback(() => {
    if (activePanel !== null && !(activePanel === 'command' && commandTrigger === 'slash')) {
      // Do not touch selectionStart/selectionEnd so click caret position in textarea stays intact.
      close({ restoreFocus: false, dismissCommand: activePanel === 'command' })
    }
  }, [activePanel, commandTrigger, close])

  // Measure workspace height budget (header, bottom bar, visualViewport soft keyboard).
  const lastVisibleBottomHeight = useRef(0)
  const measure = useCallback(() => {
    const ws = workspaceRef.current
    if (!ws) return
    const wsRect = ws.getBoundingClientRect()
    const viewportHeight = window.visualViewport?.height
    const containerHeight =
      viewportHeight && wsRect.height > 0 ? Math.min(wsRect.height, viewportHeight) : wsRect.height
    const headerHeight = headerRef.current?.getBoundingClientRect().height ?? 0
    // Sheet mode hides the composer. Measuring its zero height would immediately
    // switch back to inline mode and start a ResizeObserver feedback loop.
    const bottom = bottomRef.current
    if (bottom && !bottom.hidden) lastVisibleBottomHeight.current = bottom.getBoundingClientRect().height
    const bottomHeight = lastVisibleBottomHeight.current
    const next = computeSelectionLayout({ containerHeight, headerHeight, bottomHeight })
    setLayout(current =>
      current.mode === next.mode && current.maxPanelHeight === next.maxPanelHeight ? current : next,
    )
  }, [])

  useLayoutEffect(() => {
    measure()
    const observer =
      typeof ResizeObserver === 'function' ? new ResizeObserver(() => measure()) : null
    if (observer) {
      if (workspaceRef.current) observer.observe(workspaceRef.current)
      if (headerRef.current) observer.observe(headerRef.current)
      if (bottomRef.current) observer.observe(bottomRef.current)
    }
    const vv = window.visualViewport
    vv?.addEventListener('resize', measure)
    window.addEventListener('resize', measure)
    return () => {
      observer?.disconnect()
      vv?.removeEventListener('resize', measure)
      window.removeEventListener('resize', measure)
    }
  }, [measure, activePanel])

  const isSheet = layout.mode === 'sheet' && activePanel !== null

  // Synchronously restore scroll anchor, cursor, and focus right after React commits visibility changes.
  useLayoutEffect(() => {
    const transcript = transcriptRef.current
    if (transcript) {
      if (wasSheetRef.current && !isSheet) {
        if (options?.followBottomRef?.current) {
          transcript.scrollTop = transcript.scrollHeight
        } else if (savedScrollTopRef.current !== null) {
          transcript.scrollTop = savedScrollTopRef.current
        }
      } else if (!isSheet && options?.followBottomRef?.current) {
        transcript.scrollTop = transcript.scrollHeight
      }
    }

    if (wasSheetRef.current && !isSheet && savedCursorRef.current && textareaRef.current) {
      const input = textareaRef.current
      const len = input.value.length
      input.setSelectionRange(
        Math.min(savedCursorRef.current.start, len),
        Math.min(savedCursorRef.current.end, len),
      )
    }

    if (activePanel === null && pendingFocusRef.current) {
      const pending = pendingFocusRef.current
      pendingFocusRef.current = null
      if (pending.kind === 'trigger') {
        restoreFocusToTrigger(pending.panel, pending.commandTrigger, pending.workflowTrigger)
      } else if (pending.kind === 'textarea') {
        const input = textareaRef.current
        if (input) {
          input.focus()
          if (pending.toEnd) {
            const len = input.value.length
            input.setSelectionRange(len, len)
          } else if (savedCursorRef.current) {
            const len = input.value.length
            input.setSelectionRange(
              Math.min(savedCursorRef.current.start, len),
              Math.min(savedCursorRef.current.end, len),
            )
          }
        }
      }
    }

    wasSheetRef.current = isSheet
  }, [activePanel, isSheet, transcriptRef, textareaRef, options?.followBottomRef, restoreFocusToTrigger])

  // Outside press & Escape handling shared across all 5 mutually exclusive panels.
  useEffect(() => {
    if (activePanel === null) return
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target
      if (!(target instanceof Node)) return
      if (slotRef.current?.contains(target)) return
      if (plusTriggerRef.current?.contains(target)) return
      if (permissionTriggerRef.current?.contains(target)) return
      if (modelTriggerRef.current?.contains(target)) return
      if (workflowChipRef.current?.contains(target)) return
      // Textarea click handles non-slash dismissal on click so mousedown caret placement is never shifted.
      if (textareaRef.current?.contains(target)) return
      close({ restoreFocus: false, dismissCommand: true })
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return
      if (event.target instanceof Element && event.target.closest('dialog')) return
      event.preventDefault()
      close({ restoreFocus: 'trigger', dismissCommand: true })
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [activePanel, close, textareaRef])

  return {
    activePanel,
    commandTrigger,
    workflowTrigger,
    commandDismissed,
    layout,
    isSheet,
    regionId,
    workspaceRef,
    headerRef,
    bottomRef,
    transcriptRef,
    slotRef,
    plusTriggerRef,
    permissionTriggerRef,
    modelTriggerRef,
    workflowChipRef,
    textareaRef,
    open,
    toggle,
    close,
    resetCommandDismissed,
    handleTextareaClick,
  }
}
