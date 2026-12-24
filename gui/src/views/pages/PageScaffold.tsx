import { createContext, useContext, type ReactNode, type RefObject } from 'react'

export interface PageTab {
  id: string
  label: string
  active: boolean
  onSelect: () => void
}

export interface ShellSidebarToggleState {
  show: boolean
  expanded: boolean
  label: string
  onToggle: () => void
  buttonRef: RefObject<HTMLButtonElement | null>
}

const SidebarToggleContext = createContext<ShellSidebarToggleState | null>(null)

export function SidebarToggleProvider({
  value,
  children,
}: {
  value: ShellSidebarToggleState
  children: ReactNode
}) {
  return <SidebarToggleContext.Provider value={value}>{children}</SidebarToggleContext.Provider>
}

/**
 * Header-embedded sidebar toggle button. Renders inside the title row when
 * the shell sidebar is collapsed (desktop) or operating as an off-canvas drawer
 * (mobile). Returns null in standalone component tests.
 */
export function ShellSidebarToggle() {
  const ctx = useContext(SidebarToggleContext)
  if (!ctx || !ctx.show) return null
  return (
    <button
      ref={ctx.buttonRef}
      type="button"
      className="sidebar-toggle editor-button"
      aria-controls="workspace-sidebar"
      aria-expanded={ctx.expanded}
      aria-label={ctx.label}
      title={ctx.label}
      onClick={ctx.onToggle}
    >
      <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <rect x="1.8" y="2.8" width="12.4" height="10.4" rx="2" />
        <path d="M6 2.8v10.4" />
      </svg>
      <span className="sidebar-toggle-label">导航</span>
    </button>
  )
}

/**
 * Shared main-area page frame: sidebar toggle (when collapsed/mobile), a
 * contextual back affordance, title + scope badge, and optional section tabs.
 * On mobile, row 1 holds menu + back + title, and row 2 renders scrollable
 * tabs only when sections exist.
 */
export function PageScaffold({
  title,
  scopeLabel,
  scopeKind,
  backLabel = '← 返回对话',
  onBack,
  tabs,
  children,
}: {
  title: string
  scopeLabel?: string
  scopeKind?: 'workspace' | 'global' | 'mixed'
  backLabel?: string
  onBack: () => void
  tabs?: PageTab[]
  children: ReactNode
}) {
  return (
    <div className="page-scaffold" role="main" aria-label={title}>
      <header className="page-scaffold-header">
        <div className="page-scaffold-primary">
          <ShellSidebarToggle />
          <button type="button" className="editor-button page-back" onClick={onBack}>
            {backLabel}
          </button>
          <div className="page-scaffold-heading">
            <h1 className="page-scaffold-title" title={title}>{title}</h1>
            {scopeLabel && (
              <span
                className="page-scope-badge"
                data-scope={scopeKind ?? 'workspace'}
                title={scopeLabel}
              >
                {scopeLabel}
              </span>
            )}
          </div>
        </div>
        {tabs && tabs.length > 0 && (
          <nav className="page-scaffold-tabs" aria-label={`${title}分区`}>
            {tabs.map(tab => (
              <button
                key={tab.id}
                type="button"
                className="editor-button"
                aria-pressed={tab.active}
                aria-current={tab.active ? 'page' : undefined}
                onClick={tab.onSelect}
              >
                {tab.label}
              </button>
            ))}
          </nav>
        )}
      </header>
      <div className="page-scaffold-body">{children}</div>
    </div>
  )
}

/** Honest placeholder for a section a later package delivers. */
export function PendingSection({ packageLabel, summary, currentEntry }: {
  packageLabel: string
  summary: string
  currentEntry?: string
}) {
  return (
    <section className="page-pending" aria-label="尚未迁移的分区">
      <p className="page-pending-tag">{packageLabel}</p>
      <p>{summary}</p>
      {currentEntry && <p className="text-sm text-secondary">{currentEntry}</p>}
    </section>
  )
}
