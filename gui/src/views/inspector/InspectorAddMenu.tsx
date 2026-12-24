import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react'
import type { InspectorKind } from '../../state/inspector'
import { INSPECTOR_GROUPS, INSPECTOR_META, IconClose, IconSwitchPanels } from './meta'
import { inspectorShortcutHint } from './shortcut'

/**
 * 切换面板菜单：Enter/Space 打开（原生 button 行为）、方向键/Home/End 在所有项间移动、
 * Escape 关闭并回到触发按钮、点击外部关闭。已打开的面板可直接跳转（不产生重复标签），
 * 未打开的面板按“查看结果 / 过程 / 上下文”分组；全部打开时仍可直达任意面板。
 */
export function InspectorAddMenu({ openKinds, activeKind = null, onSelect, onClose }: {
  openKinds: readonly InspectorKind[]
  activeKind?: InspectorKind | null
  onSelect: (kind: InspectorKind) => void
  onClose?: (kind: InspectorKind) => void
}) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)
  const buttonRef = useRef<HTMLButtonElement>(null)
  const itemRefs = useRef(new Map<InspectorKind, HTMLButtonElement>())
  const shortcutHint = useMemo(() => inspectorShortcutHint(), [])
  const unopenedGroups = useMemo(
    () => INSPECTOR_GROUPS
      .map(group => ({ ...group, kinds: group.kinds.filter(kind => !openKinds.includes(kind)) }))
      .filter(group => group.kinds.length > 0),
    [openKinds],
  )
  const orderedKinds = useMemo(
    () => [...openKinds, ...unopenedGroups.flatMap(group => group.kinds)],
    [openKinds, unopenedGroups],
  )

  useEffect(() => {
    if (!open) return
    const root = rootRef.current
    const onPointerDown = (event: PointerEvent) => {
      if (root && !root.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('pointerdown', onPointerDown)
    return () => document.removeEventListener('pointerdown', onPointerDown)
  }, [open])

  // 只在开合时聚焦目标项；openKinds 变化不抢焦点。
  const initialFocus = activeKind && orderedKinds.includes(activeKind) ? activeKind : orderedKinds[0]
  useEffect(() => {
    if (open && initialFocus !== undefined) itemRefs.current.get(initialFocus)?.focus()
  }, [open])

  const close = (focusButton: boolean) => {
    setOpen(false)
    if (focusButton) buttonRef.current?.focus()
  }

  const onMenuKeyDown = (event: KeyboardEvent) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      close(true)
      return
    }
    if (orderedKinds.length === 0) return
    if (event.key === 'Home') {
      event.preventDefault()
      itemRefs.current.get(orderedKinds[0])?.focus()
      return
    }
    if (event.key === 'End') {
      event.preventDefault()
      itemRefs.current.get(orderedKinds[orderedKinds.length - 1])?.focus()
      return
    }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
    event.preventDefault()
    const focused = orderedKinds.findIndex(kind => itemRefs.current.get(kind) === document.activeElement)
    const step = event.key === 'ArrowDown' ? 1 : -1
    const next = orderedKinds[(focused + step + orderedKinds.length) % orderedKinds.length]
    itemRefs.current.get(next)?.focus()
  }

  const bindItemRef = (kind: InspectorKind) => (element: HTMLButtonElement | null) => {
    if (element) itemRefs.current.set(kind, element)
    else itemRefs.current.delete(kind)
  }

  return (
    <div className="inspector-add" ref={rootRef} onKeyDown={onMenuKeyDown}>
      <button
        type="button"
        ref={buttonRef}
        className="inspector-add-button"
        aria-label="切换面板"
        title={`切换面板（${shortcutHint}）`}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen(current => !current)}
      >
        <IconSwitchPanels />
      </button>
      {open && (
        <div role="menu" aria-label="切换面板" className="inspector-add-menu">
          <div className="flex items-center justify-between border-b border-subtle px-2.5 py-1 text-[11px] text-secondary">
            <span>切换面板</span>
            <kbd className="font-mono">{shortcutHint}</kbd>
          </div>
          {openKinds.length > 0 && (
            <div role="group" aria-label="已打开" className="pt-1">
              <p className="px-2.5 py-1 text-[11px] font-medium text-secondary">已打开（{openKinds.length}）</p>
              {openKinds.map(kind => {
                const meta = INSPECTOR_META[kind]
                const isActive = kind === activeKind
                return (
                  <div key={kind} className="flex items-center gap-1">
                    <button
                      type="button"
                      role="menuitem"
                      className="inspector-add-item flex-1"
                      aria-current={isActive ? 'true' : undefined}
                      ref={bindItemRef(kind)}
                      onClick={() => { onSelect(kind); setOpen(false) }}
                    >
                      <span className="flex w-full items-center justify-between gap-2">
                        <span className={isActive ? 'font-medium text-accent' : undefined}>{meta.label}</span>
                        <span className={isActive ? 'menu-note font-medium text-accent' : 'menu-note'}>
                          {isActive ? '当前' : '已打开'}
                        </span>
                      </span>
                    </button>
                    {onClose && (
                      <button
                        type="button"
                        className="inspector-tab-close shrink-0"
                        aria-label={`关闭${meta.label}`}
                        title={`关闭${meta.label}（Delete）`}
                        onClick={event => {
                          event.stopPropagation()
                          const remaining = orderedKinds.filter(item => item !== kind)
                          onClose(kind)
                          if (remaining.length === 0) setOpen(false)
                          else itemRefs.current.get(remaining[0])?.focus()
                        }}
                      >
                        <IconClose />
                      </button>
                    )}
                  </div>
                )
              })}
            </div>
          )}
          {unopenedGroups.map((group, index) => (
            <div
              key={group.id}
              role="group"
              aria-label={group.label}
              className={openKinds.length > 0 || index > 0 ? 'mt-1 border-t border-subtle pt-1' : 'pt-1'}
            >
              <p className="px-2.5 py-1 text-[11px] font-medium text-secondary">{group.label}</p>
              {group.kinds.map(kind => {
                const meta = INSPECTOR_META[kind]
                return (
                  <button
                    key={kind}
                    type="button"
                    role="menuitem"
                    className="inspector-add-item"
                    ref={bindItemRef(kind)}
                    onClick={() => { onSelect(kind); setOpen(false) }}
                  >
                    <span>{meta.label}</span>
                    <span className="menu-note">{meta.description}</span>
                  </button>
                )
              })}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
