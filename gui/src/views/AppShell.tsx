import { ChatWorkspace } from './ChatWorkspace'
import { LazySettingsPage } from './settings/LazySettingsPage'
import { Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { ApiError, type ApiClient, type WorkspaceEntry, type WorkspaceList } from '../api/client'
import type { RunViewWire, SessionWire, WorkflowRunWire } from '../api/types'
import { createInitialSidebarState, type SidebarState, type SidebarStore } from '../state/sidebar'
import type { WorkspaceSubscriptionCoordinator } from '../state/workspaceSubscriptions'
import {
  formatBackLabel,
  viewForLocation,
  type AppLocation,
  type NavigationStore,
  type ToolsSection,
} from '../state/navigation'
import { TaskPlanStore } from '../state/taskPlan'
import type { SyncState, SyncStore } from '../state/sync'
import { ConnectionBanner, redactTechnicalDetail, summarizeLocalDraftState } from './ConnectionBanner'
import { CopyButton } from './lib/markdownParts'
import { WorkspaceSidebar } from './Sidebar'
import { PageScaffold, ShellSidebarToggle, SidebarToggleProvider } from './pages/PageScaffold'
import { WorkspaceCatalogContext } from './management/hooks'
import type { Theme } from '../state/theme'
import type { PendingOperationsStore } from '../state/pendingOperations'
import { RunPlanReadError } from './RunPlanReadError'

import { retryableLazy } from '../components/retryableLazy'

const PlanReviewWorkspace = retryableLazy(() => import('./PlanReviewWorkspace').then(module => ({default: module.PlanReviewWorkspace})))
const WorkspaceKnowledgePage = retryableLazy(() => import('./knowledge/WorkspaceKnowledgePage').then(module => ({default: module.WorkspaceKnowledgePage})))
const WorkspaceToolsPage = retryableLazy(() => import('./tools/WorkspaceToolsPage').then(module => ({default: module.WorkspaceToolsPage})))
const WorkspaceEditorPage = retryableLazy(() => import('./editor/WorkspaceEditorPage').then(module => ({default: module.WorkspaceEditorPage})))
const LazyWorkspaceManagerDialog = retryableLazy(() => import('./WorkspaceManager').then(module => ({default: module.WorkspaceManagerDialog})))

const MOBILE_SIDEBAR = '(max-width: 700px)'
const noopSubscribe = () => () => {}

export interface BootStatusView {
  status: 'loading' | 'error' | 'empty' | 'needs-selection' | 'ready'
  errorMessage?: string
  selectionReason?: string
  unavailableWorkspaceId?: string | null
  workspaces?: WorkspaceEntry[]
  onRetryBoot?: () => void
}

function emptySyncState(boot?: BootStatusView): SyncState {
  const connection =
    boot?.status === 'error'
      ? 'offline'
      : boot?.status === 'loading'
        ? 'connecting'
        : 'live'
  return {
    connection,
    cursor: 0,
    capabilitiesRevision: 0,
    sessions: new Map(),
    tasks: new Map(),
    workflowRuns: new Map(),
    pendingApprovals: new Map(),
    approvalsChecking: false,
    approvalsError: null,
    lastEventAt: null,
  }
}

/**
 * Unified workbench shell across boot loading, no-workspace / selection, and
 * active workspace states. Keeping one shell mounted ensures settings and
 * other non-workspace forms retain unsaved inputs, focus, and leave guards
 * when workspace resolution completes in the background.
 */
export function AppShell({
  client,
  store,
  sidebarStore,
  workspaceId,
  bindingEpoch = 0,
  subscriptionCoordinator,
  activeCoreInstanceId = null,
  pendingOperations,
  navigation,
  selectedSessionId,
  storage,
  persistenceNotice,
  boot,
  initialSession,
  onInitialSession,
  onSelectSession,
  onSwitchWorkspace,
  onWorkspaceRemoved,
  onSessionMissing,
  onCreateSession,
  onPersistSession,
  theme,
  onThemeChange,
}: {
  client: ApiClient
  store: SyncStore | null
  sidebarStore: SidebarStore
  workspaceId: string | null
  bindingEpoch?: number
  subscriptionCoordinator?: WorkspaceSubscriptionCoordinator
  activeCoreInstanceId?: string | null
  pendingOperations?: PendingOperationsStore
  navigation: NavigationStore
  selectedSessionId: string | null
  storage?: Storage
  persistenceNotice?: string | null
  boot?: BootStatusView
  initialSession?: () => Promise<string | null>
  onInitialSession?: (workspaceId: string, sessionId: string | null) => void
  onSelectSession: (workspaceId: string, sessionId: string) => void | Promise<boolean>
  onSwitchWorkspace: (workspaceId: string) => void | Promise<boolean>
  onWorkspaceRemoved?: (updated: WorkspaceList, removedId: string) => void
  onSessionMissing?: (workspaceId: string, sessionId: string) => void
  onCreateSession: (workspaceId: string) => Promise<boolean | void>
  /** Durable creation is deferred until the first Prompt in a local draft. */
  onPersistSession?: (workspaceId: string, key?: string) => Promise<SessionWire>
  theme: Theme
  onThemeChange: (theme: Theme) => void
}) {
  // Desktop starts with the sidebar open and collapses into the header toggle;
  // mobile starts collapsed and uses the header menu toggle + off-canvas drawer.
  const [mobileOverlay, setMobileOverlay] = useState(
    () => typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia(MOBILE_SIDEBAR).matches
      : false,
  )
  const [sidebarOpen, setSidebarOpen] = useState(
    () => typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? !window.matchMedia(MOBILE_SIDEBAR).matches
      : true,
  )
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const media = window.matchMedia(MOBILE_SIDEBAR)
    const sync = () => {
      setMobileOverlay(media.matches)
      setSidebarOpen(!media.matches)
    }
    media.addEventListener('change', sync)
    return () => media.removeEventListener('change', sync)
  }, [])

  const { location, returnTo } = useSyncExternalStore(navigation.subscribe, navigation.getState)
  const activeView = viewForLocation(location)
  const [preferredToolsSection, setPreferredToolsSection] = useState<ToolsSection | null>(() =>
    location.kind === 'tools' ? location.section : null,
  )
  useEffect(() => {
    if (location.kind === 'tools') setPreferredToolsSection(location.section)
  }, [location])

  const previousView = useRef(activeView)
  const lastChatFocusRef = useRef<HTMLElement | null>(null)
  useEffect(() => {
    const prior = previousView.current
    previousView.current = activeView
    if (prior !== 'chat' && activeView === 'chat') {
      requestAnimationFrame(() => {
        const area = document.querySelector<HTMLElement>('.app-content')
        if (area && document.activeElement && area.contains(document.activeElement)) return
        const saved = lastChatFocusRef.current
        if (saved && saved.isConnected && !saved.closest('[hidden], [inert]') && !(saved as HTMLButtonElement).disabled) {
          saved.focus()
          return
        }
        document.querySelector<HTMLElement>('.app-content textarea[aria-label="消息输入"]')?.focus()
      })
    }
  }, [activeView])

  const sidebarRef = useRef<HTMLElement>(null)
  const sidebarToggleRef = useRef<HTMLButtonElement | null>(null)
  const restoreToggleFocusRef = useRef(false)
  const wasMobileDrawerOpen = useRef(false)

  const closeSidebarWithFocus = useCallback(() => {
    const focusWasInside = Boolean(
      sidebarRef.current && document.activeElement && sidebarRef.current.contains(document.activeElement),
    )
    if (mobileOverlay || focusWasInside) {
      restoreToggleFocusRef.current = true
    }
    setSidebarOpen(false)
  }, [mobileOverlay])

  useEffect(() => {
    if (mobileOverlay && sidebarOpen) {
      wasMobileDrawerOpen.current = true
      requestAnimationFrame(() => {
        const firstFocusable = sidebarRef.current?.querySelector<HTMLElement>(
          'button:not(:disabled), input:not(:disabled), summary, [tabindex]:not([tabindex="-1"])',
        )
        firstFocusable?.focus()
      })
      return
    }
    if (!sidebarOpen && (restoreToggleFocusRef.current || wasMobileDrawerOpen.current)) {
      wasMobileDrawerOpen.current = false
      if (restoreToggleFocusRef.current) {
        restoreToggleFocusRef.current = false
        requestAnimationFrame(() => {
          sidebarToggleRef.current?.focus()
        })
      }
    }
  }, [sidebarOpen, mobileOverlay])

  const closeMobileAfter = async (result: void | boolean | Promise<boolean | void>) => {
    if ((await result) === false || !mobileOverlay) return
    wasMobileDrawerOpen.current = false
    restoreToggleFocusRef.current = false
    setSidebarOpen(false)
    requestAnimationFrame(() => {
      const target =
        document.querySelector<HTMLElement>('.app-content textarea[aria-label="消息输入"]') ??
        sidebarToggleRef.current
      target?.focus()
    })
  }

  const navigate = useCallback(
    (target: AppLocation, returnTarget?: AppLocation) => navigation.navigate(target, returnTarget),
    [navigation],
  )
  // Every main-area page offers a contextual back button whose label tracks returnTo.
  const backTarget = returnTo ?? ({ kind: 'chat' } as AppLocation)
  const backLabel = formatBackLabel(backTarget)
  const backToChat = useCallback(() => { void navigate(backTarget) }, [navigate, backTarget])
  // Sidebar top-level navigation carries returnTo so deep pages can return to
  // the originating chat; navigating between pages keeps the original target.
  const navigateFromSidebar = useCallback(
    (target: AppLocation) => navigate(target, location.kind === 'chat' ? { kind: 'chat' } : backTarget),
    [navigate, location, backTarget],
  )
  const openFromChat = useCallback((target: AppLocation, returnTarget?: AppLocation) => {
    void navigate(target, returnTarget ?? { kind: 'chat' })
  }, [navigate])

  const registerGuard = navigation.registerDirtyGuard
  const fallbackState = useMemo(() => emptySyncState(boot), [boot?.status])
  const state = useSyncExternalStore(
    store ? store.subscribe : noopSubscribe,
    store ? store.getState : () => fallbackState,
  )
  const emptySidebarState = useMemo<SidebarState>(() => createInitialSidebarState(), [])
  const sidebarState = useSyncExternalStore(
    typeof sidebarStore.subscribe === 'function' ? sidebarStore.subscribe : noopSubscribe,
    typeof sidebarStore.getState === 'function' ? sidebarStore.getState : () => emptySidebarState,
  )
  const activeWorkspaceEntry = workspaceId
    ? sidebarState.workspaces.find(w => w.workspace_id === workspaceId)
    : undefined
  const activeWorkspaceName = activeWorkspaceEntry?.display_name

  const planStore = useMemo(() => workspaceId && selectedSessionId
    ? new TaskPlanStore(client, workspaceId, selectedSessionId) : null, [client, selectedSessionId, workspaceId])

  const patchRequest = useRef(0)
  useLayoutEffect(() => () => {
    patchRequest.current += 1
  }, [client, navigation, selectedSessionId, store, workspaceId])

  const openWorkflowPatch = useCallback(
    async (run: WorkflowRunWire, view: RunViewWire) => {
      const origin = navigation.getState()
      if (workspaceId === null || origin.location.kind !== 'chat') return
      const key = ++patchRequest.current
      const originHash = window.location.hash
      const stillCurrent = () => patchRequest.current === key &&
        navigation.getState() === origin && window.location.hash === originHash
      const storeRun = store?.getState().workflowRuns.get(run.workflow_run_id)?.run
      let latestView = view
      const latestVersion = Math.max(run.row_version, storeRun?.row_version ?? 0)
      if (latestVersion > view.run.row_version) {
        try {
          const fresh = await client.getRunView(run.workflow_run_id)
          if (fresh.run.workflow_run_id === run.workflow_run_id && fresh.run.row_version >= view.run.row_version) {
            latestView = fresh
          }
        } catch {
          // Keep the previous coherent snapshot so an OCC conflict can offer a reload.
        }
      }
      if (!stillCurrent() || latestView.run.workflow_run_id !== run.workflow_run_id) return
      await navigation.navigate(
        {
          kind: 'patch',
          runId: run.workflow_run_id,
          editor: { key, workspaceId, sessionId: selectedSessionId, view: latestView },
        },
        { kind: 'chat' },
        stillCurrent,
      )
    },
    [client, navigation, selectedSessionId, store, workspaceId],
  )

  const patchContext = location.kind === 'patch' &&
    location.editor?.workspaceId === workspaceId &&
    (location.editor?.sessionId === undefined || location.editor.sessionId === selectedSessionId) &&
    location.editor?.view.run.workflow_run_id === location.runId ? location.editor : null
  const bookmarkRequest = useRef(0)
  const [bookmarkRetry, setBookmarkRetry] = useState(0)
  const [bookmarkState, setBookmarkState] = useState<{
    location: AppLocation
    workspaceId: string
    client: ApiClient
    retrying: boolean
    error?: unknown
  } | null>(null)
  const activeBookmarkFailure = bookmarkState !== null &&
    'error' in bookmarkState &&
    bookmarkState.location === location &&
    bookmarkState.workspaceId === workspaceId &&
    bookmarkState.client === client
    ? bookmarkState
    : null

  useEffect(() => {
    if (location.kind !== 'patch' || patchContext || !workspaceId ||
        navigation.getState().location !== location) return
    let active = true
    const requestId = ++bookmarkRequest.current
    const origin = navigation.getState()
    const originHash = window.location.hash
    const stillCurrent = () =>
      active &&
      bookmarkRequest.current === requestId &&
      navigation.getState().location === location &&
      window.location.hash === originHash
    setBookmarkState(prev =>
      prev !== null &&
      'error' in prev &&
      prev.location === location &&
      prev.workspaceId === workspaceId &&
      prev.client === client
        ? { ...prev, retrying: true }
        : null,
    )
    void client.getRunView(location.runId).then(view => {
      if (!stillCurrent()) return
      if (view.run.workflow_run_id !== location.runId) {
        setBookmarkState({
          location,
          workspaceId,
          client,
          retrying: false,
          error: new ApiError(403, 'forbidden', '当前无法查看该运行。'),
        })
        return
      }
      setBookmarkState(null)
      navigation.replace(
        {
          kind: 'patch',
          runId: location.runId,
          editor: { key: ++patchRequest.current, workspaceId, view },
        },
        origin.returnTo ?? undefined,
      )
    }, (error: unknown) => {
      if (!stillCurrent()) return
      setBookmarkState({
        location,
        workspaceId,
        client,
        retrying: false,
        error,
      })
    })
    return () => {
      active = false
      bookmarkRequest.current += 1
    }
  }, [bookmarkRetry, client, location, navigation, patchContext, workspaceId])
  const closeRunReview = useCallback(() => navigate(backTarget), [navigate, backTarget])
  const pendingApprovals = [...state.pendingApprovals.values()]

  const [bootManagerOpen, setBootManagerOpen] = useState(false)
  const [bootManagerTarget, setBootManagerTarget] = useState<string | null>(null)

  const bootReadyForSidebar = boot ? boot.status !== 'loading' && boot.status !== 'error' : true
  const sidebarToggleContextValue = useMemo(
    () => ({
      show: !sidebarOpen || mobileOverlay,
      expanded: sidebarOpen,
      label: '导航与会话',
      onToggle: () => setSidebarOpen(open => !open),
      buttonRef: sidebarToggleRef,
    }),
    [sidebarOpen, mobileOverlay],
  )

  const openBootSettings = useCallback((section: 'providers' | 'appearance' = 'providers') => {
    void navigate({ kind: 'settings', section }, { kind: 'chat' })
  }, [navigate])
  const confirmLeave = useCallback(() => navigation.confirmLeave(), [navigation])

  return (
    <div className={`app-shell${sidebarOpen ? '' : ' is-sidebar-closed'}`}
      onKeyDown={event => { if (event.key === 'Escape' && mobileOverlay && sidebarOpen) closeSidebarWithFocus() }}>
      {mobileOverlay && sidebarOpen && (
        <button className="sidebar-backdrop" aria-label="关闭导航遮罩" onClick={closeSidebarWithFocus} />
      )}
      <aside
        ref={sidebarRef}
        id="workspace-sidebar"
        className={`app-sidebar ${mobileOverlay && sidebarOpen ? 'is-open' : ''}`}
        aria-label="导航与会话"
        aria-hidden={mobileOverlay ? !sidebarOpen : undefined}
      >
        <WorkspaceSidebar
          store={sidebarStore}
          activeWorkspaceId={workspaceId}
          activeSessionId={selectedSessionId}
          connection={state.connection}
          pendingApprovals={pendingApprovals}
          location={location}
          preferredToolsSection={preferredToolsSection}
          autoLoad={bootReadyForSidebar}
          storage={storage}
          onNavigate={target => {
            void navigateFromSidebar(target).then(ok => {
              if (ok && mobileOverlay) {
                wasMobileDrawerOpen.current = false
                restoreToggleFocusRef.current = false
                setSidebarOpen(false)
              }
            })
          }}
          onSelectSession={(workspace, session) => { void closeMobileAfter(onSelectSession(workspace, session)) }}
          onCreateSession={workspace => closeMobileAfter(onCreateSession(workspace))}
          onSwitchWorkspace={async workspace => {
            const ok = (await onSwitchWorkspace(workspace)) !== false
            if (ok) await closeMobileAfter(true)
            return ok
          }}
          onWorkspaceRemoved={onWorkspaceRemoved}
          subscriptionCoordinator={subscriptionCoordinator}
          activeCoreInstanceId={activeCoreInstanceId}
          pendingOperations={pendingOperations}
          confirmLeave={confirmLeave}
          onCollapse={closeSidebarWithFocus}
        />
      </aside>
      <div className="app-content" inert={mobileOverlay && sidebarOpen}>
        <WorkspaceCatalogContext.Provider value={sidebarState.workspacesLoaded ? sidebarState.workspaces : null}>
        <SidebarToggleProvider value={sidebarToggleContextValue}>
          {store !== null && boot?.status !== 'error' && (
            <ConnectionBanner
              connection={state.connection}
              onRetry={() => store.retry()}
              storage={storage}
              unknownTasksCount={state.tasks.size + state.workflowRuns.size}
              technicalDetail={`workspace=${workspaceId ?? 'none'}; cursor=${state.cursor}; connection=${state.connection}`}
            />
          )}
          {persistenceNotice && (
            <div role="status" className="storage-scope-banner">
              {persistenceNotice}
            </div>
          )}

          {workspaceId ? (
            <div
              className={activeView === 'chat' ? 'flex min-h-0 flex-1' : 'hidden'}
              onFocusCapture={event => {
                if (activeView === 'chat' && event.target instanceof HTMLElement) {
                  lastChatFocusRef.current = event.target
                }
              }}
            >
              <ChatWorkspace
                key={`${workspaceId}:${bindingEpoch}`}
                client={client}
                store={store!}
                sessionPlanStore={planStore}
                workspaceId={workspaceId}
                workspaceName={activeWorkspaceName}
                subscriptionCoordinator={subscriptionCoordinator}
                pendingOperations={pendingOperations}
                activeCoreInstanceId={activeCoreInstanceId}
                cursor={state.cursor}
                selected={selectedSessionId}
                foreground={activeView === 'chat'}
                storage={storage}
                initialSession={initialSession}
                onInitialSession={onInitialSession}
                onSelectSession={onSelectSession}
                onSessionMissing={onSessionMissing}
                onCreateSession={onCreateSession}
                onPersistSession={onPersistSession}
                onSessionUpserted={session => sidebarStore.upsertSession(workspaceId, session)}
                onSettings={() => { void navigate({ kind: 'settings', section: 'providers' }, { kind: 'chat' }) }}
                onWorkflowEdit={(run, view) => { void openWorkflowPatch(run, view) }}
                onNavigate={openFromChat}
                onPauseTurn={(ws, sid, request) => client.chatGuiPause(ws, sid, request)}
                registerGuard={registerGuard}
              />
            </div>
          ) : activeView === 'chat' ? (
            <BootMainSurface
              boot={boot}
              storage={storage}
              onOpenManager={target => { setBootManagerTarget(target ?? null); setBootManagerOpen(true) }}
              onSelectWorkspace={id => { void onSwitchWorkspace(id) }}
              onOpenSettings={openBootSettings}
            />
          ) : null}

          <Suspense fallback={<p role="status" className="p-6">正在加载页面…</p>}>
            {patchContext !== null ? (
              <PlanReviewWorkspace
                key={patchContext.key}
                client={client}
                run={patchContext.view.run}
                view={patchContext.view}
                workspaceId={patchContext.workspaceId}
                planStore={planStore}
                connection={state.connection}
                registerGuard={registerGuard}
                onClose={closeRunReview}
              />
            ) : location.kind === 'patch' ? (
              <PageScaffold title="运行计划" backLabel={backLabel} onBack={() => void closeRunReview()}>
                {activeBookmarkFailure !== null ? (
                  <RunPlanReadError
                    error={activeBookmarkFailure.error}
                    retrying={activeBookmarkFailure.retrying}
                    onRetry={() => setBookmarkRetry(count => count + 1)}
                  />
                ) : (
                  <p role="status" className="p-4">正在读取运行计划…</p>
                )}
              </PageScaffold>
            ) : activeView === 'knowledge' ? (
              workspaceId !== null ? (
                <WorkspaceKnowledgePage
                  key={`${workspaceId}:${bindingEpoch}`}
                  client={client}
                  workspaceId={workspaceId}
                  section={location.kind === 'knowledge' ? location.section : 'profile'}
                  focus={location.kind === 'knowledge' ? location.focus : undefined}
                  connected={state.connection === 'live'}
                  backLabel={backLabel}
                  registerGuard={registerGuard}
                  onNavigate={section => { void navigate({ kind: 'knowledge', section }, returnTo ?? undefined) }}
                  onBack={backToChat}
                />
              ) : boot?.status === 'loading' ? (
                <PageScaffold
                  title="项目知识与偏好"
                  scopeLabel="正在连接工作区"
                  scopeKind="workspace"
                  backLabel={backLabel}
                  onBack={backToChat}
                >
                  <p role="status" className="p-6">正在确认 Core 与项目目录，请稍候…</p>
                </PageScaffold>
              ) : (
                <PageScaffold
                  title="项目知识与偏好"
                  scopeLabel="需先选择项目"
                  scopeKind="workspace"
                  backLabel={backLabel}
                  onBack={backToChat}
                >
                  <div className="p-6 space-y-3">
                    <p>项目知识与偏好绑定具体项目，请先打开项目文件夹。</p>
                    <button type="button" className="editor-button approval-primary-action" onClick={() => { setBootManagerTarget(null); setBootManagerOpen(true) }}>
                      打开项目文件夹
                    </button>
                  </div>
                </PageScaffold>
              )
            ) : activeView === 'tools' ? (
              <WorkspaceToolsPage
                key={`${workspaceId ?? ''}:${bindingEpoch}`}
                client={client}
                workspaceId={workspaceId}
                section={location.kind === 'tools' ? location.section : 'skills'}
                item={location.kind === 'tools' ? location.item : undefined}
                connected={state.connection === 'live'}
                backLabel={backLabel}
                registerGuard={registerGuard}
                onNavigate={section => { void navigate({ kind: 'tools', section }, returnTo ?? undefined) }}
                onBack={backToChat}
              />
            ) : activeView === 'settings' ? (
              <LazySettingsPage
                key={bindingEpoch}
                client={client}
                section={location.kind === 'settings' ? location.section : 'providers'}
                workspaceId={workspaceId}
                connection={state.connection}
                theme={theme}
                onThemeChange={onThemeChange}
                registerGuard={registerGuard}
                backLabel={backLabel}
                onManageTools={() => { void navigate({ kind: 'tools', section: 'skills' }, location) }}
                onManageWorkflows={() => { void navigate({ kind: 'editor', target: 'workflows' }, location) }}
                onNavigate={section => { void navigate({ kind: 'settings', section }, returnTo ?? undefined) }}
                onBack={backToChat}
              />
            ) : activeView === 'edit' ? (
              <WorkspaceEditorPage
                key={`${workspaceId ?? ''}:${bindingEpoch}`}
                client={client}
                backLabel={backLabel}
                onManageTools={() => { void navigate({ kind: 'tools', section: 'skills' }, location) }}
                onManageAgents={() => { void navigate({ kind: 'settings', section: 'agents' }, location) }}
                onBack={backToChat}
                registerGuard={registerGuard}
              />
            ) : null}
          </Suspense>

          {!workspaceId && bootManagerOpen && (
            <Suspense fallback={null}>
              <LazyWorkspaceManagerDialog
                client={sidebarStore.client}
                sidebarStore={sidebarStore}
                selected={workspaceId}
                subscriptionCoordinator={subscriptionCoordinator}
                activeCoreInstanceId={activeCoreInstanceId}
                pendingOperations={pendingOperations}
                confirmLeave={confirmLeave}
                onWorkspaceRemoved={onWorkspaceRemoved}
                onSelect={async id => {
                  const ok = (await onSwitchWorkspace(id)) !== false
                  if (ok) {
                    setBootManagerOpen(false)
                    setBootManagerTarget(null)
                  }
                  return ok
                }}
                open={bootManagerOpen}
                onClose={() => {
                  setBootManagerOpen(false)
                  setBootManagerTarget(null)
                }}
                initialTarget={bootManagerTarget}
                onChange={() => void sidebarStore.loadAll({ force: true })}
              />
            </Suspense>
          )}
        </SidebarToggleProvider>
        </WorkspaceCatalogContext.Provider>
      </div>
    </div>
  )
}

function BootMainSurface({
  boot,
  storage,
  onOpenManager,
  onSelectWorkspace,
  onOpenSettings,
}: {
  boot?: BootStatusView
  storage?: Storage
  onOpenManager: (target?: string | null) => void
  onSelectWorkspace: (id: string) => void
  onOpenSettings: (section?: 'providers' | 'appearance') => void
}) {
  const status = boot?.status ?? 'empty'
  const items = boot?.workspaces ?? []
  const unavailableEntry = boot?.unavailableWorkspaceId
    ? items.find(w => w.workspace_id === boot.unavailableWorkspaceId)
    : undefined
  const draftState = status === 'error' ? summarizeLocalDraftState(storage) : null
  const errorDetail = redactTechnicalDetail(
    [
      `boot_status=${status}`,
      boot?.errorMessage ? `detail=${boot.errorMessage}` : '',
      `route=${typeof window !== 'undefined' ? window.location.hash || '#/chat' : '#/chat'}`,
    ]
      .filter(Boolean)
      .join('; '),
  )

  return (
    <main className="boot-surface" aria-label="工作台状态">
      <header className="chat-session-header">
        <div className="chat-session-header-start">
          <ShellSidebarToggle />
          <div className="chat-session-title">
            <h1 className="page-scaffold-title">
              {status === 'loading'
                ? '正在连接服务'
                : status === 'error'
                  ? '暂时连不上本地服务'
                  : status === 'needs-selection'
                    ? '选择项目'
                    : '开始使用 Morrow'}
            </h1>
          </div>
        </div>
      </header>

      <div className="boot-surface-body">
        {status === 'loading' ? (
          <section className="boot-card" aria-label="启动进度">
            <p role="status">正在确认 Core 与项目目录，请稍候…</p>
          </section>
        ) : status === 'error' ? (
          <section className="boot-card" aria-label="连接错误">
            <p role="alert" className="text-sm text-secondary">
              连接恢复前无法确认任务状态。不会自动重发。
            </p>
            {draftState?.summary && (
              <p className="text-sm text-secondary">{draftState.summary}</p>
            )}
            <div className="boot-actions">
              <button
                type="button"
                className="editor-button approval-primary-action"
                onClick={boot?.onRetryBoot}
              >
                重试连接
              </button>
            </div>
            <details className="text-xs text-secondary">
              <summary>技术详情</summary>
              <div className="mt-2 space-y-2">
                <p className="font-mono break-all">{errorDetail}</p>
                <CopyButton text={errorDetail} label="复制技术详情" />
              </div>
            </details>
            <div className="selection-panel-footer">
              <div className="boot-actions">
                <button type="button" className="exec-link" onClick={() => onOpenSettings('providers')}>
                  模型设置
                </button>
                <button type="button" className="exec-link" onClick={() => onOpenSettings('appearance')}>
                  外观设置
                </button>
              </div>
            </div>
          </section>
        ) : status === 'needs-selection' ? (
          <section className="boot-card" aria-label="选择可用工作区">
            <p role="status">{boot?.selectionReason ?? '请选择要打开的项目文件夹。'}</p>
            {unavailableEntry && !unavailableEntry.available && (
              <div className="boot-unavailable-note">
                <span>{unavailableEntry.display_name}（{unavailableEntry.path}）目录不可用</span>
                <button
                  type="button"
                  className="editor-button"
                  onClick={() => onOpenManager(unavailableEntry.workspace_id)}
                >
                  重连目录
                </button>
              </div>
            )}
            <ul className="boot-workspace-list" aria-label="可用工作区列表">
              {items.map(w => (
                <li key={w.workspace_id} className="boot-workspace-row">
                  <div className="boot-workspace-meta">
                    <strong title={w.display_name}>{w.display_name}</strong>
                    <span title={w.path}>{w.path}</span>
                  </div>
                  {w.available ? (
                    <button
                      type="button"
                      className="editor-button approval-primary-action"
                      onClick={() => onSelectWorkspace(w.workspace_id)}
                    >
                      打开工作区
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="editor-button"
                      onClick={() => onOpenManager(w.workspace_id)}
                    >
                      目录失效 · 管理
                    </button>
                  )}
                </li>
              ))}
            </ul>
            <div className="boot-actions">
              <button
                type="button"
                className="editor-button approval-primary-action"
                onClick={() => onOpenManager(null)}
              >
                打开项目文件夹
              </button>
            </div>
            <div className="selection-panel-footer">
              <div className="boot-actions">
                <button type="button" className="exec-link" onClick={() => onOpenSettings('providers')}>
                  模型设置
                </button>
                <button type="button" className="exec-link" onClick={() => onOpenSettings('appearance')}>
                  外观设置
                </button>
              </div>
            </div>
          </section>
        ) : (
          <section className="boot-card" aria-label="初始化工作区">
            <p>选择一个本地项目，或继续最近的工作。</p>
            <div className="boot-actions">
              <button
                type="button"
                className="editor-button approval-primary-action"
                onClick={() => onOpenManager(null)}
              >
                打开项目文件夹
              </button>
            </div>
            <div className="selection-panel-footer">
              <div className="boot-actions">
                <button type="button" className="exec-link" onClick={() => onOpenSettings('providers')}>
                  模型设置
                </button>
                <button type="button" className="exec-link" onClick={() => onOpenSettings('appearance')}>
                  外观设置
                </button>
              </div>
            </div>
          </section>
        )}
      </div>
    </main>
  )
}
