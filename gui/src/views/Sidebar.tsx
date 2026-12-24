import { Suspense, useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import type { WorkspaceEntry, WorkspaceList } from '../api/client'
import type { ApprovalWire, SessionWire } from '../api/types'
import { retryableLazy } from '../components/retryableLazy'
import { DraftStorage } from '../state/chat'
import { isLocalDraft } from '../state/localDraft'
import type { AppLocation, ToolsSection } from '../state/navigation'
import { PendingOperationsStore } from '../state/pendingOperations'
import { DEFAULT_VISIBLE_SESSIONS, MAX_SESSION_WINDOW, SidebarStore, type SidebarState } from '../state/sidebar'
import { SafeStorage, createBrowserSafeStorage } from '../state/storage'
import type { ConnectionState } from '../state/sync'
import type { WorkspaceSubscriptionCoordinator } from '../state/workspaceSubscriptions'
import { ICON_PATHS } from './inspector/meta'
import { CONNECTION_LABELS, formatTimestamp } from './lib/labels'
import { CopyButton } from './lib/markdownParts'
import { useDismissablePopover } from './lib/popover'

const LazyWorkspaceManagerDialog = retryableLazy(() =>
  import('./WorkspaceManager').then(module => ({ default: module.WorkspaceManagerDialog })),
)
const LazySessionRowMenuBody = retryableLazy(() =>
  import('./SessionLifecycleControls').then(module => ({ default: module.SessionRowMenuBody })),
)
/** Footer copy is space-bound; the full label rides on `title`. */
const CONNECTION_SHORT: Record<ConnectionState, string> = {
  connecting: '连接中', live: '本地服务已连接', reconnecting: '重连中', offline: '离线', unauthorized: '令牌无效',
}

/** Single-line row label; untitled sessions use a readable product default. */
export function sessionTitle(session: SessionWire): string {
  return session.metadata?.title || '新对话'
}

/**
 * Single workbench sidebar: brand + search + collapse on the top row, primary
 * "新对话" action, scrollable workspace/session tree, collapsible "项目管理"
 * group with scope honesty, and settings + connection status footer.
 */
export function WorkspaceSidebar({
  store,
  activeWorkspaceId,
  activeSessionId,
  connection,
  pendingApprovals,
  location,
  preferredToolsSection = null,
  autoLoad = true,
  storage,
  onNavigate,
  onSelectSession,
  onCreateSession,
  onCollapse,
  onSwitchWorkspace,
  onWorkspaceRemoved,
  subscriptionCoordinator,
  activeCoreInstanceId = null,
  pendingOperations,
  confirmLeave,
}: {
  store: SidebarStore
  activeWorkspaceId: string | null
  activeSessionId: string | null
  connection: ConnectionState
  pendingApprovals: number | ApprovalWire[]
  /** Current location; nav rows highlight from its kind. */
  location: AppLocation
  /** Last explicitly chosen tools section to restore from the sidebar entry. */
  preferredToolsSection?: ToolsSection | null
  /** Disable auto directory fetch while the app root boot request is still pending/failed. */
  autoLoad?: boolean
  storage?: Storage
  /** Single navigation entry point (guards run inside the store). */
  onNavigate: (location: AppLocation) => void
  onSelectSession: (workspaceId: string, sessionId: string) => void
  onCreateSession: (workspaceId: string) => Promise<void>
  onCollapse: () => void
  onSwitchWorkspace: (workspaceId: string) => unknown | Promise<boolean>
  onWorkspaceRemoved?: (updated: WorkspaceList, removedId: string) => void
  subscriptionCoordinator?: WorkspaceSubscriptionCoordinator
  activeCoreInstanceId?: string | null
  pendingOperations?: PendingOperationsStore
  confirmLeave?: () => Promise<boolean>
}) {
  const [fallbackPendingOps] = useState(
    () =>
      pendingOperations ??
      new PendingOperationsStore({
        storage:
          storage instanceof SafeStorage
            ? storage
            : storage
              ? new SafeStorage('session', () => storage)
              : createBrowserSafeStorage('session'),
      }),
  )
  const activePendingOps = pendingOperations ?? fallbackPendingOps
  const state = useSyncExternalStore(store.subscribe, store.getState)
  const treeRef = useRef<HTMLElement>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [creatingIn, setCreatingIn] = useState<string | null>(null)
  const [managing, setManaging] = useState<string | null>(null)
  const [managerOpen, setManagerOpen] = useState(false)
  const [mgmtOpen, setMgmtOpen] = useState(true)
  const activeFilters = [state.archived && '已归档', state.includeExecution && '执行会话'].filter(Boolean)
  const pendingBySession = new Map<string, Set<string>>()
  if (Array.isArray(pendingApprovals)) {
    for (const approval of pendingApprovals) {
      for (const session of [approval.session_id, approval.origin_session_id]) {
        if (!session) continue
        const ids = pendingBySession.get(session) ?? new Set<string>()
        ids.add(approval.approval_id)
        pendingBySession.set(session, ids)
      }
    }
  }

  useEffect(() => {
    store.setActiveWorkspace?.(activeWorkspaceId)
  }, [store, activeWorkspaceId])

  useEffect(() => {
    if (autoLoad) void store.ensureLoaded()
  }, [store, autoLoad])

  const activeWsEntry = activeWorkspaceId
    ? state.workspaces.find(w => w.workspace_id === activeWorkspaceId)
    : undefined
  const activeCollapsed = activeWorkspaceId ? (state.collapsed[activeWorkspaceId] ?? false) : false
  const activeShown = activeWorkspaceId && !activeCollapsed
    ? (state.sessions[activeWorkspaceId] ?? []).slice(0, state.visible[activeWorkspaceId] ?? DEFAULT_VISIBLE_SESSIONS)
    : []
  const activeSessionVisible = Boolean(activeSessionId && activeShown.some(s => s.session_id === activeSessionId))
  const activeWsBooting = activeWorkspaceId
    ? state.groupStatus[activeWorkspaceId] === 'loading' &&
      (state.sessions[activeWorkspaceId]?.length ?? 0) === 0 &&
      !activeCollapsed
    : false
  const showLocateBar = Boolean(
    activeWorkspaceId &&
    activeSessionId &&
    !isLocalDraft(activeSessionId) &&
    activeWsEntry?.available &&
    !activeSessionVisible &&
    !activeWsBooting,
  )
  const anyGroupLoading =
    state.loading ||
    state.searchProgress !== null ||
    state.workspaces.some(w => state.groupStatus[w.workspace_id] === 'loading')
  const anyGroupError =
    Boolean(state.error) ||
    state.workspaces.some(w => state.groupStatus[w.workspace_id] === 'error' || Boolean(state.errors[w.workspace_id]))
  const anyGroupMatch = state.workspaces.some(w => (state.sessions[w.workspace_id]?.length ?? 0) > 0)
  const showGlobalNoMatch =
    state.committedSearch !== '' &&
    state.workspaces.length > 0 &&
    !anyGroupLoading &&
    !anyGroupError &&
    !anyGroupMatch &&
    state.workspaces.some(w => state.groupStatus[w.workspace_id] === 'loaded')

  const scrollToSession = (workspaceId: string, sessionId: string) => {
    requestAnimationFrame(() => {
      treeRef.current?.querySelector(`[data-session-row="${workspaceId}:${sessionId}"]`)
        ?.scrollIntoView?.({block: 'nearest'})
    })
  }
  const openSession = (workspaceId: string, sessionId: string) => {
    store.expandGroup(workspaceId)
    onSelectSession(workspaceId, sessionId)
    scrollToSession(workspaceId, sessionId)
  }
  const create = async (workspaceId: string) => {
    if (creatingIn !== null) return
    setCreatingIn(workspaceId); setActionError(null)
    try { await onCreateSession(workspaceId) } catch (error) {
      setActionError(error instanceof Error ? error.message : '创建失败；重试使用同一请求编号')
    } finally { setCreatingIn(null) }
  }
  // After a workspace remount the tree re-renders from the surviving store;
  // bring the selected session back into view.
  useEffect(() => {
    if (activeWorkspaceId !== null && activeSessionId !== null) {
      scrollToSession(activeWorkspaceId, activeSessionId)
    }
  }, [activeWorkspaceId, activeSessionId])

  const toolsTargetSection: ToolsSection =
    location.kind === 'tools' ? location.section : (preferredToolsSection ?? 'catalog')

  return <>
    <header className="sidebar-top">
      <div className="sidebar-brand"><span className="sidebar-brand-name">Morrow</span></div>
      <span className="sidebar-top-actions">
        <button type="button" className="icon-button" aria-label="搜索对话" title="搜索对话"
          aria-expanded={state.searchOpen} onClick={() => store.setSearchOpen(!state.searchOpen)}>
          <IconSearch/>
        </button>
        <button type="button" className="icon-button" aria-label="收起侧栏" title="收起侧栏" onClick={onCollapse}>
          <IconPanel/>
        </button>
      </span>
    </header>
    <div className="sidebar-primary-actions">
      <button type="button" className="sidebar-new-chat" disabled={creatingIn !== null || activeWorkspaceId === null}
        onClick={() => {if (activeWorkspaceId !== null) void create(activeWorkspaceId)}}>
        <IconCompose/><span>新对话</span>
      </button>
    </div>
    {state.searchOpen && <div className="sidebar-search">
      <div className="w-full space-y-1">
        <input autoFocus aria-label="搜索对话" className="workspace-input" placeholder="搜索标题或会话 ID…"
          value={state.search} onChange={event => store.setSearch(event.target.value)}
          onKeyDown={event => {if (event.key === 'Escape') store.setSearchOpen(false)}}/>
        <span className="menu-note block">范围：全部已打开项目的对话</span>
      </div>
      <SessionFilters store={store} archived={state.archived} includeExecution={state.includeExecution}/>
    </div>}
    {activeFilters.length > 0 && <div className="sidebar-search flex-wrap text-xs">
      <span>筛选：{activeFilters.join('、')}</span>
      <button type="button" className="editor-button" onClick={() => store.clearFilters()}>清除筛选</button>
    </div>}
    {!state.searchOpen && state.search.trim() !== '' && <div className="sidebar-search flex-wrap text-xs">
      <span>关键词：{state.search.trim()}</span>
      <button type="button" className="editor-button" onClick={() => store.setSearch('')}>清除关键词</button>
    </div>}
    {(showLocateBar || state.locateNotice || state.locateError) && (
      <div className="sidebar-search flex-wrap text-xs">
        {showLocateBar && activeWorkspaceId && activeSessionId && (
          <button
            type="button"
            className="editor-button"
            onClick={() => {
              void store.locateCurrentSession(activeWorkspaceId, activeSessionId).then(ok => {
                if (ok) scrollToSession(activeWorkspaceId, activeSessionId)
              })
            }}
          >
            在列表中定位
          </button>
        )}
        {state.locateNotice && <span role="status" className="menu-note">{state.locateNotice}</span>}
        {state.locateError && <span role="alert" className="tree-error">{state.locateError}</span>}
      </div>
    )}
    <nav
      ref={treeRef}
      className="sidebar-tree"
      aria-label="工作区与会话"
      onKeyDown={event => {
        if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
        const target = event.target as HTMLElement | null
        if (!target || (!target.classList.contains('ws-main') && !target.classList.contains('sess-main'))) return
        const items = [...(treeRef.current?.querySelectorAll<HTMLButtonElement>('button.ws-main, button.sess-main') ?? [])]
        const index = items.indexOf(target as HTMLButtonElement)
        if (index < 0) return
        const nextIndex = event.key === 'ArrowDown' ? index + 1 : index - 1
        if (nextIndex >= 0 && nextIndex < items.length) {
          event.preventDefault()
          items[nextIndex]!.focus()
        }
      }}
    >
      <div className="tree-caption-row">
        <p className="tree-caption" aria-hidden="true">工作区</p>
        <button
          type="button"
          className="icon-button"
          aria-label="刷新工作区"
          title="刷新工作区"
          disabled={state.loading}
          onClick={() => void store.loadAll({ force: true })}
        >
          <IconRefresh/>
        </button>
      </div>
      {state.searchProgress && (
        <p role="status" className="tree-empty">
          已查询 {state.searchProgress.completed}/{state.searchProgress.total} 个项目
        </p>
      )}
      {state.workspaces.map(workspace => (
        <WorkspaceGroup
          key={workspace.workspace_id}
          store={store}
          state={state}
          workspace={workspace}
          isCurrent={workspace.workspace_id === activeWorkspaceId}
          currentSessionId={workspace.workspace_id === activeWorkspaceId ? activeSessionId : null}
          creating={creatingIn === workspace.workspace_id}
          onOpenSession={openSession}
          onSwitchWorkspace={id => {setActionError(null); onSwitchWorkspace(id)}}
          onCreate={id => void create(id)}
          onManage={id => { setManaging(id); setManagerOpen(true) }}
          pendingBySession={workspace.workspace_id === activeWorkspaceId ? pendingBySession : undefined}
          pendingOperations={activePendingOps}
          activeCoreInstanceId={activeCoreInstanceId}
        />
      ))}
      {showGlobalNoMatch && <p className="tree-empty">无匹配会话</p>}
      {state.error && <p role="alert" className="tree-error">{state.error}
        {' '}<button type="button" className="editor-button" disabled={state.loading} onClick={() => void store.loadAll({ force: true })}>重试</button>
      </p>}
      {state.workspaces.length === 0 && !state.error && (
        <div className="tree-empty">
          <p>{state.loading || !autoLoad ? '正在加载…' : '暂无项目；请先打开项目文件夹。'}</p>
          {!state.loading && autoLoad && (
            <button type="button" className="editor-button mt-2" onClick={() => { setManaging(null); setManagerOpen(true) }}>
              打开项目文件夹
            </button>
          )}
        </div>
      )}
      {actionError !== null && <p role="alert" className="tree-error">{actionError}</p>}
    </nav>
    <div className="sidebar-mgmt-group">
      <button
        type="button"
        className="sidebar-mgmt-toggle"
        aria-expanded={mgmtOpen}
        aria-controls="sidebar-mgmt-nav"
        onClick={() => setMgmtOpen(open => !open)}
      >
        <span>项目管理</span>
        <span className="sidebar-mgmt-chevron"><IconChevron/></span>
      </button>
      {mgmtOpen && (
        <nav id="sidebar-mgmt-nav" className="sidebar-nav" aria-label="快捷导航">
          <span className="px-2 pb-1 text-[11px] text-secondary">管理当前选中项目</span>
          <button type="button" aria-current={location.kind === 'knowledge' ? 'page' : undefined}
            title="当前项目画像、行为偏好与知识库"
            onClick={() => onNavigate({kind:'knowledge',section: location.kind === 'knowledge' ? location.section : 'profile'})}>
            <IconBook/><span>项目知识与偏好</span>
          </button>
          <button type="button" aria-current={location.kind === 'tools' ? 'page' : undefined}
            title="工具目录、项目与全局 Skills / MCP 服务"
            onClick={() => onNavigate({kind:'tools',section: toolsTargetSection})}>
            <IconPlug/><span>技能与 MCP 工具</span>
          </button>
          <button type="button" aria-current={location.kind === 'editor' && location.target === 'workflows' ? 'page' : undefined}
            title="全局工作流模板与项目编排策略"
            onClick={() => onNavigate({kind:'editor',target:'workflows'})}>
            <IconWorkflow/><span>工作流模板</span>
          </button>
        </nav>
      )}
    </div>
    <footer className="sidebar-footer-row">
      <span className="footer-actions">
        <button type="button" className="settings-entry" title="设置"
          aria-current={location.kind === 'settings' ? 'page' : undefined}
          onClick={() => onNavigate({kind:'settings',section:'providers'})}>
          <IconGear/><span>设置</span>
        </button>
        <SettingsPopover storage={storage} onOpen={openSession}/>
      </span>
      <span className="footer-status" title={CONNECTION_LABELS[connection]}>
        <i aria-hidden="true" className={`connection-dot connection-${connection}`}/>
        <span aria-live="polite">{CONNECTION_SHORT[connection]}</span>
        {(Array.isArray(pendingApprovals) ? pendingApprovals.length : pendingApprovals) > 0 && <span className="footer-approvals">待审批 {Array.isArray(pendingApprovals) ? pendingApprovals.length : pendingApprovals}</span>}
      </span>
    </footer>
    {managerOpen && (
      <Suspense fallback={null}>
        <LazyWorkspaceManagerDialog
          client={store.client}
          sidebarStore={store}
          selected={activeWorkspaceId}
          subscriptionCoordinator={subscriptionCoordinator}
          activeCoreInstanceId={activeCoreInstanceId}
          pendingOperations={activePendingOps}
          confirmLeave={confirmLeave}
          onWorkspaceRemoved={onWorkspaceRemoved}
          onSelect={async id => {
            const ok = (await onSwitchWorkspace(id)) !== false
            if (ok) {
              setManagerOpen(false)
              setManaging(null)
            }
            return ok
          }}
          open={managerOpen}
          onClose={() => { setManagerOpen(false); setManaging(null) }}
          initialTarget={managing}
          onChange={() => void store.loadAll({ force: true })}
        />
      </Suspense>
    )}
  </>
}

function SessionFilters({store, archived, includeExecution}: {
  store: SidebarStore; archived: boolean; includeExecution: boolean
}) {
  const menu = useDismissablePopover()
  return <details ref={menu} className="row-menu filter-menu">
    <summary className="icon-button" aria-label="筛选会话" title="筛选会话"><IconFilter/></summary>
    <div className="row-menu-popover">
      <label><input type="checkbox" checked={archived} onChange={event => store.setArchived(event.target.checked)}/> 仅看已归档</label>
      <label><input type="checkbox" checked={includeExecution} onChange={event => store.setIncludeExecution(event.target.checked)}/> 显示执行会话</label>
    </div>
  </details>
}

function closeMenu(menu: {current: HTMLDetailsElement | null}) {
  if (menu.current) menu.current.open = false
}

/**
 * One workspace group: a fixed 36px header row (collapse arrow + folder +
 * name, with ＋ and … on hover) over its indented session rows.
 */
function WorkspaceGroup({
  store, state, workspace,
  isCurrent, currentSessionId, creating, onOpenSession, onSwitchWorkspace, onCreate, onManage,
  pendingBySession, pendingOperations, activeCoreInstanceId,
}: {
  store: SidebarStore
  state: SidebarState
  workspace: WorkspaceEntry
  isCurrent: boolean
  currentSessionId: string | null
  creating: boolean
  onOpenSession: (workspaceId: string, sessionId: string) => void
  onSwitchWorkspace: (workspaceId: string) => void
  onCreate: (workspaceId: string) => void
  onManage: (workspaceId: string) => void
  pendingBySession?: Map<string, Set<string>>
  pendingOperations: PendingOperationsStore
  activeCoreInstanceId: string | null
}) {
  const wid = workspace.workspace_id
  const sessions = state.sessions[wid] ?? []
  const visible = state.visible[wid] ?? DEFAULT_VISIBLE_SESSIONS
  const nextCursor = state.nextCursor[wid] ?? null
  const canGoNewer = !!state.windowCursors[wid]?.length
  const loadError = state.errors[wid] || null
  const groupStatus = state.groupStatus[wid] ?? (workspace.available ? 'idle' : 'unavailable')
  const staleWithError = state.staleWithError[wid] === true
  const orderStale = state.orderStale[wid] === true
  const collapsed = state.collapsed[wid] ?? false
  const loadingAll = state.loading
  const loadingMore = state.loadingMore[wid] === true
  const searching = state.committedSearch !== ''
  const name = workspace.display_name
  const shown = sessions.slice(0, visible)
  const hidden = sessions.length - shown.length
  const wsMenu = useDismissablePopover()
  return <section className="ws-group">
    <div className={`ws-row${isCurrent ? ' is-active' : ''}`}>
      <button type="button" className="ws-toggle" aria-expanded={!collapsed}
        aria-label={`${collapsed ? '展开' : '收起'}工作区 ${name}`} title={collapsed ? '展开' : '收起'}
        onClick={() => store.toggleCollapsed(workspace.workspace_id)}>
        <IconChevron/>
      </button>
      <button type="button" className="ws-main"
        aria-current={isCurrent ? 'true' : undefined}
        title={workspace.available ? workspace.path : `${workspace.path}（目录失效）`}
        onClick={() => onSwitchWorkspace(workspace.workspace_id)}>
        <IconFolder/>
        <span className="ws-name">{name}</span>
        {isCurrent && <span className="ws-badge">当前</span>}
        {!workspace.available && <span className="ws-badge">失效</span>}
      </button>
      <span className="row-actions">
        <button type="button" className="icon-button" disabled={creating} title={`在 ${name} 新建会话`}
          aria-label={`在 ${name} 新建会话`} onClick={() => onCreate(workspace.workspace_id)}>
          <IconPlus/>
        </button>
        <details ref={wsMenu} className="row-menu ws-menu">
          <summary className="icon-button" title={`工作区操作 · ${name}`} aria-label={`工作区操作：${name}`}>
            <IconDots/>
          </summary>
          <div className="row-menu-popover">
            <button type="button" onClick={() => {closeMenu(wsMenu); onManage(workspace.workspace_id)}}>管理工作区…</button>
          </div>
        </details>
      </span>
    </div>
    {!collapsed && <>
      {orderStale && <p role="status" className="sess-empty">列表已更新</p>}
      {canGoNewer && <button type="button" className="sess-more" onClick={() => void store.moveWindow(workspace.workspace_id, 'newer')}>较新的会话</button>}
      {shown.length > 0 && <ul className="sess-rows">
        {shown.map(session => (
          <SessionRow key={session.session_id} workspaceId={workspace.workspace_id} session={session}
            current={session.session_id === currentSessionId} store={store}
            pendingCount={pendingBySession?.get(session.session_id)?.size ?? 0}
            pendingOperations={pendingOperations}
            activeCoreInstanceId={activeCoreInstanceId}
            onOpen={() => onOpenSession(workspace.workspace_id, session.session_id)}/>
        ))}
      </ul>}
      {loadError && (
        <p className="sess-empty" role="alert">
          {staleWithError && shown.length > 0 ? '旧结果（刷新失败）' : loadError}{' '}
          <button type="button" className="editor-button" onClick={() => void store.refreshWorkspace(workspace.workspace_id)}>重试</button>
        </p>
      )}
      {shown.length === 0 && !loadError && (
        <p className="sess-empty">
          {!workspace.available || groupStatus === 'unavailable'
            ? '目录失效'
            : groupStatus === 'loading' || (loadingAll && groupStatus !== 'loaded')
              ? '正在加载…'
              : searching
                ? '此项目无匹配'
                : '暂无会话'}
        </p>
      )}
      {(hidden > 0 || (nextCursor !== null && sessions.length < MAX_SESSION_WINDOW)) && (
        <button type="button" className="sess-more" disabled={loadingAll || loadingMore}
          onClick={() => void store.loadMore(workspace.workspace_id)}>
          显示更多{nextCursor !== null ? `（已载入 ${sessions.length}+）` : `（${hidden}）`}
        </button>
      )}
      {nextCursor !== null && sessions.length >= MAX_SESSION_WINDOW && hidden <= 0 &&
        <button type="button" className="sess-more" onClick={() => void store.moveWindow(workspace.workspace_id, 'older')}>更早的会话</button>}
    </>}
  </section>
}

const SESSION_HEALTH_LABELS: Record<SessionWire['health'], string | null> = {
  ok: null, needs_recovery: '待恢复', quarantined: '已隔离', read_only: '只读',
}

/** One session row: single-line title with ellipsis, status dot, and a … menu. */
export function SessionRow({workspaceId, session, current, store, pendingCount = 0, pendingOperations, activeCoreInstanceId = null, onOpen}: {
  workspaceId: string
  session: SessionWire
  current: boolean
  store: SidebarStore
  pendingCount?: number
  pendingOperations?: PendingOperationsStore
  activeCoreInstanceId?: string | null
  onOpen: () => void
}) {
  const title = sessionTitle(session)
  const running = session.lifecycle === 'active' && session.execution_status === 'running'
  const awaitingApproval = session.execution_status === 'awaiting_approval' || pendingCount > 0
  const archived = session.lifecycle === 'archived'
  const health = session.health === 'ok' ? null : SESSION_HEALTH_LABELS[session.health] ?? '状态待确认'
  const status = awaitingApproval ? '待审批' : health ??
    (session.execution_status === 'awaiting_acceptance' ? '待验收'
      : session.execution_status === 'waiting_for_provider' ? '等待模型服务'
      : session.execution_status === 'blocked' ? '工作流阻塞' : running ? '运行中' : null)
  const suffix = [archived ? '已归档' : '', status, health !== status ? health : null, formatTimestamp(session.updated_at)]
    .filter(Boolean).join(' · ')
  return <li className={`sess-row${current ? ' is-current' : ''}${archived ? ' is-archived' : ''}`}
    data-session-row={`${workspaceId}:${session.session_id}`}>
    <button type="button" className="sess-main" aria-current={current ? 'true' : undefined}
      title={`${title} · ${suffix}`} onClick={onOpen}>
      {session.metadata?.pinned && <span className="sess-pin" title="已置顶" aria-label="已置顶"><IconPin/></span>}
      <span className="sess-title">{title}</span>
      {current && <span className="ws-badge">当前</span>}
      {status && pendingCount === 0 && <i className={`sess-dot ${status === '运行中' ? 'dot-run' : 'dot-attention'}`}
        title={status} aria-label={status}/>}
      {pendingCount > 0 && <span className="sess-approval-badge" title={`${pendingCount} 个待审批`} aria-label={`${pendingCount} 个待审批`}>{pendingCount}</span>}
    </button>
    <SessionRowMenu
      workspaceId={workspaceId}
      session={session}
      store={store}
      pendingOperations={pendingOperations}
      activeCoreInstanceId={activeCoreInstanceId}
      onOpen={onOpen}
    />
  </li>
}

/** … menu per session row: rename, pin, archive / restore. */
function SessionRowMenu({
  workspaceId,
  session,
  store,
  pendingOperations,
  activeCoreInstanceId = null,
  onOpen,
}: {
  workspaceId: string
  session: SessionWire
  store: SidebarStore
  pendingOperations?: PendingOperationsStore
  activeCoreInstanceId?: string | null
  onOpen: () => void
}) {
  const menu = useDismissablePopover()
  const [fallbackPendingOps] = useState(() => pendingOperations ?? new PendingOperationsStore())
  const activePendingOps = pendingOperations ?? fallbackPendingOps
  const coreInstanceId = activeCoreInstanceId ?? 'unknown'
  const [menuOpen, setMenuOpen] = useState(false)
  const [openSeq, setOpenSeq] = useState(0)
  const label = sessionTitle(session)

  return <details ref={menu} className="row-menu sess-menu"
    onToggle={event => {
      const next = (event.target as HTMLDetailsElement).open
      setMenuOpen(next)
      if (next) setOpenSeq(v => v + 1)
    }}>
    <summary className="icon-button" title={`会话操作 · ${label}`} aria-label={`会话操作：${label}`}>
      <IconDots/>
    </summary>
    <div className="row-menu-popover">
      {menuOpen ? (
        <Suspense fallback={<p className="text-xs text-secondary">正在加载…</p>}>
          <LazySessionRowMenuBody
            key={openSeq}
            workspaceId={workspaceId}
            session={session}
            store={store}
            pendingOperations={activePendingOps}
            coreInstanceId={coreInstanceId}
            onClose={() => closeMenu(menu)}
            onOpen={onOpen}
          />
        </Suspense>
      ) : (
        <button type="button" disabled>
          {session.lifecycle === 'archived'
            ? '恢复对话'
            : session.current_task_run_id
              ? '结束当前任务并归档'
              : '归档对话'}
        </button>
      )}
    </div>
  </details>
}

/** Session-scoped composer drafts. Theme and diagnostics now live in settings. */
function SettingsPopover({storage, onOpen}: {storage?: Storage; onOpen: (workspace: string, session: string) => void}) {
  const menu = useDismissablePopover()
  // A fast close/reopen may dispatch only one toggle, with open still true.
  const [opening, setOpening] = useState(0)
  const [draftsOpen, setDraftsOpen] = useState(false)
  return <details ref={menu} className="row-menu settings-menu"
    onToggle={event => { if (event.currentTarget.open) setOpening(value => value + 1) }}>
    <summary className="icon-button" title="更多选项（草稿管理）" aria-label="更多选项">
      <IconDots/>
    </summary>
    <div className="row-menu-popover sidebar-settings-popover">
      <button type="button" aria-expanded={draftsOpen} onClick={() => setDraftsOpen(value => !value)}>草稿管理</button>
      {draftsOpen && <DraftManagerSection key={opening} storage={storage} onOpen={(workspace, session) => {
        closeMenu(menu)
        onOpen(workspace, session)
      }}/>}
    </div>
  </details>
}

/** Per-tab composer drafts, listed for copy + cleanup (storage quota recovery). */
function DraftManagerSection({storage, onOpen}: {storage?: Storage; onOpen: (workspace: string, session: string) => void}) {
  const [drafts] = useState(() => new DraftStorage(storage ?? createBrowserSafeStorage('session')))
  // Bumped on every mutation so the entry list re-reads sessionStorage.
  const [, setRevision] = useState(0)
  const entries = Object.entries(drafts.entries())
  const clear = (key: string) => {
    drafts.remove(key)
    window.dispatchEvent(new CustomEvent('morrow:draft-cleared', {detail: key}))
    setRevision(value => value + 1)
  }
  return <div className="draft-manager">
    <p>草稿仅保留至此标签页关闭。</p>
    {entries.length === 0 && <p className="draft-none">暂无草稿。</p>}
    {entries.map(([key, value]) => {
      const [workspaceId, sessionId] = parseDraftKey(key)
      return <div key={key} className="draft-entry">
        <p className="draft-key">{value.trim().slice(0, 24) || '未发送的首轮设置'} · {value.length} 字符</p>
        <div className="draft-entry-actions">
          <button type="button" onClick={() => onOpen(workspaceId, sessionId)}>继续编辑</button>
          <CopyButton text={value} label="复制草稿"/>
          <button type="button" onClick={() => clear(key)}>清除此草稿</button>
        </div>
      </div>
    })}
  </div>
}

function parseDraftKey(key: string): [string, string] {
  try {
    const value: unknown = JSON.parse(key)
    if (Array.isArray(value) && value.length === 2 && value.every(item => typeof item === 'string')) {
      return value as [string, string]
    }
  } catch { /* fall through to the raw key */ }
  return [key, key]
}

/* 16-grid stroke icons, sized 15px (12px for the chevron / pin). */
function Icon({children, size = 15}: {children: ReactNode; size?: number}) {
  return <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor"
    strokeWidth={1.4} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{children}</svg>
}
const IconSearch = () => <Icon><circle cx="7.2" cy="7.2" r="4.4"/><path d="M10.6 10.6 14 14"/></Icon>
const IconPanel = () => <Icon><rect x="1.8" y="2.8" width="12.4" height="10.4" rx="2"/><path d="M6.2 2.8v10.4"/><path d="M11.6 6.4 9.8 8l1.8 1.6"/></Icon>
const IconCompose = () => <Icon><path d="M8 2.5H4A1.5 1.5 0 0 0 2.5 4v8A1.5 1.5 0 0 0 4 13.5h8a1.5 1.5 0 0 0 1.5-1.5V8"/><path d="M11.2 2.7a1.4 1.4 0 0 1 2 2L7.6 10.3l-2.6.6.6-2.6Z"/></Icon>
const IconBook = () => <Icon><path d="M2.8 3a1.5 1.5 0 0 1 1.5-1.5h8.4v11.7H4.3A1.5 1.5 0 0 0 2.8 14.7V3Z"/><path d="M6 5.2h4M6 8h2.8"/></Icon>
const IconPlug = () => <Icon><path d="M6 2.5v3M10 2.5v3M4.5 5.5h7v3a3.5 3.5 0 0 1-7 0v-3ZM8 12v2.5"/></Icon>
const IconWorkflow = () => <Icon><path d={ICON_PATHS.workflow}/></Icon>
const IconChevron = () => <Icon size={12}><path d="m6 3.5 4.5 4.5L6 12.5"/></Icon>
const IconFolder = () => <Icon><path d={ICON_PATHS.artifacts}/></Icon>
const IconPlus = () => <Icon><path d={ICON_PATHS.plus}/></Icon>
const IconDots = () => <Icon><circle cx="3.2" cy="8" r="1" fill="currentColor" stroke="none"/><circle cx="8" cy="8" r="1" fill="currentColor" stroke="none"/><circle cx="12.8" cy="8" r="1" fill="currentColor" stroke="none"/></Icon>
const IconGear = () => <Icon><circle cx="8" cy="8" r="2.2"/><path d="M8 1.8v1.7M8 12.5v1.7M2.9 4.9l1.5.9M11.6 10.2l1.5.9M2.9 11.1l1.5-.9M11.6 5.8l1.5-.9"/></Icon>
const IconFilter = () => <Icon><path d="M2.5 3.5h11l-4.2 5v4l-2.6 1.4v-5.4Z"/></Icon>
const IconPin = () => <Icon size={11}><path d="m8 1.8 1.5 3.2 3.4.5-2.5 2.4.6 3.4L8 9.6l-3 1.7.6-3.4L3.1 5.5l3.4-.5Z"/></Icon>
const IconRefresh = () => <Icon size={13}><path d="M13.2 8a5.2 5.2 0 1 1-1.4-3.6"/><path d="M13.2 2.4v2.8h-2.8"/></Icon>
