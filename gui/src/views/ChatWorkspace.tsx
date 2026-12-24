import type { AppLocation, DirtyGuard } from '../state/navigation'
import { AppErrorBoundary } from '../components/ErrorBoundary'
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { type ApiClient } from '../api/client'
import { type ChatCapabilities } from '../api/chat'
import type { SessionWire, WorkflowRunWire, RunViewWire } from '../api/types'
import type { SyncStore } from '../state/sync'
import { DraftStorage } from '../state/chat'
import { TaskPlanStore } from '../state/taskPlan'
import type { WorkspaceSubscriptionCoordinator } from '../state/workspaceSubscriptions'
import type { GuiPauseRequest } from '../api/contracts'
import { commandId } from './lib/editor'
import { InspectorStore } from '../state/inspector'
import { FileBufferStore } from '../state/fileBuffer'
import { isLocalDraft } from '../state/localDraft'
import { PendingOperationsStore } from '../state/pendingOperations'
import { createBrowserSafeStorage, SafeStorage } from '../state/storage'
import { DraftSession } from './chat/DraftSession'
import { ShellSidebarToggle } from './pages/PageScaffold'
import { SessionChat, type PlanHandoff } from './ChatSession'

/**
 * The chat surface. The session tree lives in the App-level sidebar; this
 * component receives the selected session (`selected`) and routes explicit
 * switches — including fork targets — through `onSelectSession`, which enforces
 * the cancellable draft guard before any workspace/session change.
 *
 * First-visit resolution (`selected === null`) updates only the workspace's
 * candidate session via `onInitialSession` without triggering navigation, leave
 * prompts, or focus theft. When a workspace has no sessions yet, `DraftSession`
 * is presented directly with zero `POST /sessions` until first submission.
 */
export function ChatWorkspace({
  client,
  store,
  workspaceId,
  workspaceName,
  selected,
  storage,
  initialSession,
  onInitialSession,
  onSelectSession,
  onSessionMissing,
  onCreateSession,
  onPersistSession,
  onSessionUpserted,
  onSettings,
  onWorkflowEdit,
  onNavigate,
  onPauseTurn,
  registerGuard,
  sessionPlanStore,
  subscriptionCoordinator,
  pendingOperations,
  activeCoreInstanceId = null,
  foreground = true,
}: {
  client: ApiClient
  store: SyncStore
  workspaceId: string
  workspaceName?: string
  cursor: number
  selected: string | null
  foreground?: boolean
  storage?: Storage
  initialSession?: () => Promise<string | null>
  onInitialSession?: (wsId: string, sid: string | null) => void
  onSelectSession: (wsId: string, sid: string) => void
  onSessionMissing?: (wsId: string, sid: string) => void
  onCreateSession: (wsId: string) => Promise<void | boolean>
  onPersistSession?: (wsId: string, key?: string) => Promise<SessionWire>
  onSessionUpserted: (session: SessionWire) => void
  onSettings: () => void
  onWorkflowEdit: (run: WorkflowRunWire, view: RunViewWire) => void
  onNavigate: (location: AppLocation, returnTo?: AppLocation) => void
  onPauseTurn?: (workspaceId: string, sessionId: string, request: GuiPauseRequest) => Promise<unknown>
  registerGuard?: (guard: DirtyGuard) => () => void
  sessionPlanStore?: TaskPlanStore | null
  subscriptionCoordinator?: WorkspaceSubscriptionCoordinator
  pendingOperations?: PendingOperationsStore
  activeCoreInstanceId?: string | null
}) {
  const [safeStorage] = useState<Storage>(() => storage ?? createBrowserSafeStorage('session'))
  const [fallbackPendingOps] = useState(
    () =>
      pendingOperations ??
      new PendingOperationsStore({
        storage:
          safeStorage instanceof SafeStorage
            ? safeStorage
            : new SafeStorage('session', () => safeStorage),
      }),
  )
  const activePendingOps = pendingOperations ?? fallbackPendingOps
  const [capabilities, setCapabilities] = useState<ChatCapabilities | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loadTick, setLoadTick] = useState(0)
  const [drafts] = useState(() => new DraftStorage(safeStorage))
  const capabilitiesRevision = useSyncExternalStore(
    store.subscribe,
    () => store.getState().capabilitiesRevision,
  )
  const capabilitiesWorkspace = useRef(workspaceId)
  useEffect(() => {
    let cancelled = false
    setError(null)
    if (capabilitiesWorkspace.current !== workspaceId) {
      capabilitiesWorkspace.current = workspaceId
      setCapabilities(null)
    }
    client.capabilities().then(caps => {
      if (cancelled) return
      if (caps.interaction_protocol_version !== 1 || !caps.features.chat?.available) {
        throw new Error('当前 Core 不支持 Chat 协议 1。')
      }
      setCapabilities(caps)
    }).catch((err: unknown) => {
      if (!cancelled) setError(err instanceof Error ? err.message : '无法加载会话')
    })
    return () => { cancelled = true }
  }, [client, workspaceId, capabilitiesRevision, loadTick])

  const planStore = useMemo(
    () =>
      sessionPlanStore !== undefined
        ? sessionPlanStore
        : selected === null
          ? null
          : new TaskPlanStore(client, workspaceId, selected),
    [client, workspaceId, selected, sessionPlanStore],
  )

  // First visit: resolve only the workspace's candidate session without forcing navigation.
  const [initialState, setInitialState] = useState<{
    workspaceId: string
    status: 'pending' | 'resolved' | 'error'
  }>(() => ({ workspaceId, status: selected !== null ? 'resolved' : 'pending' }))
  const [initialRetryTick, setInitialRetryTick] = useState(0)

  useEffect(() => {
    if (selected !== null) {
      setInitialState({ workspaceId, status: 'resolved' })
      return
    }
    let cancelled = false
    setInitialState({ workspaceId, status: 'pending' })
    const first = initialSession?.() ?? client.searchSessions(workspaceId).then(page => page.sessions[0]?.session_id ?? null)
    void first.then(
      session => {
        if (cancelled) return
        if (session !== null) {
          if (onInitialSession) onInitialSession(workspaceId, session)
          else onSelectSession(workspaceId, session)
        } else {
          onInitialSession?.(workspaceId, null)
        }
        setInitialState({ workspaceId, status: 'resolved' })
      },
      () => {
        if (!cancelled) setInitialState({ workspaceId, status: 'error' })
      },
    )
    return () => { cancelled = true }
  }, [client, workspaceId, selected, initialSession, onInitialSession, onSelectSession, initialRetryTick])

  const create = useCallback(async () => {
    setError(null)
    try {
      await onCreateSession(workspaceId)
    } catch (e) {
      setError(e instanceof Error ? e.message : '创建失败；重试使用同一请求编号')
      throw e
    }
  }, [onCreateSession, workspaceId])

  // Inspector 外壳状态独立于 Chat 正文，按
  // workspaceId + sessionId 隔离并持久化到 sessionStorage，跨工作区重建可恢复。
  const [inspector] = useState(() => new InspectorStore({ storage: safeStorage }))
  const planHandoff = useRef<PlanHandoff | null>(null)
  // 文件编辑缓冲区：与 Inspector 外壳同生命周期，草稿只在内存中，切标签/隐藏
  // 面板不丢，但不写入任何浏览器存储。
  const [fileBuffers] = useState(() => new FileBufferStore(client))
  useEffect(() => {
    if (!registerGuard) return
    const guard: DirtyGuard = {
      isDirty: () => fileBuffers.hasDirty(),
      confirmLeave: async () => {
        if (!fileBuffers.hasDirty()) return true
        // When FileInspector is mounted, it owns the interactive save/discard dialog;
        // fallback here protects dirty buffers even if the inspector tab was closed.
        const handled = await inspector.confirmDirtyLeave()
        if (!handled) return false
        if (!fileBuffers.hasDirty()) return true
        if (typeof window !== 'undefined' && typeof window.confirm === 'function') {
          const ok = window.confirm('有未保存的文件修改，确认放弃并离开？')
          if (!ok) return false
          for (const item of fileBuffers.dirtyBuffers()) {
            fileBuffers.discardDraft({ workspaceId: item.workspaceId, sessionId: item.sessionId }, item.path)
          }
          return true
        }
        return false
      },
    }
    return registerGuard(guard)
  }, [registerGuard, fileBuffers, inspector])
  const draftSelected = isLocalDraft(selected)
  const persistSession = onPersistSession ?? ((wsId: string, key?: string) => client.createChatSession(wsId, key ?? commandId('chat_session')))
  const initialChecking = selected === null && (initialState.workspaceId !== workspaceId || initialState.status === 'pending')
  const initialFailed = selected === null && initialState.workspaceId === workspaceId && initialState.status === 'error'
  const fallbackDraftId = `draft_home_${workspaceId}`

  return (
    <main className="chat-layout" data-workspace-id={workspaceId}>
      <div className="chat-main">
        {error && (
          <div role="alert" className="p-3">
            {error}{' '}
            <button className="editor-button" onClick={() => setLoadTick(t => t + 1)}>
              重试连接
            </button>
          </div>
        )}
        {!capabilities ? (
          <>
            <header className="chat-session-header">
              <div className="chat-session-header-start">
                <ShellSidebarToggle />
                <div className="chat-session-title">
                  <h2>{workspaceName || '对话'}</h2>
                </div>
              </div>
            </header>
            <p className="p-6" role="status">正在连接 Chat…</p>
          </>
        ) : draftSelected ? (
          <DraftSession
            onNavigate={onNavigate}
            key={`${workspaceId}:${selected}`}
            client={client}
            workspace={workspaceId}
            workspaceName={workspaceName}
            draftId={selected!}
            capabilities={capabilities}
            drafts={drafts}
            storage={safeStorage}
            registerGuard={registerGuard}
            onPersistSession={persistSession}
            onSelectSession={(sid, draftId) => {
              if (draftId !== undefined) planHandoff.current = { workspaceId, sessionId: sid, draftId }
              onSelectSession(workspaceId, sid)
            }}
            onSessionUpserted={onSessionUpserted}
            onSettings={onSettings}
          />
        ) : selected ? (
          <AppErrorBoundary key={`${workspaceId}:${selected}`}>
            <SessionChat
              key={`${workspaceId}:${selected}`}
              client={client}
              store={store}
              capabilities={capabilities}
              sessionId={selected}
              workspaceName={workspaceName}
              foreground={foreground}
              drafts={drafts}
              storage={safeStorage}
              planStore={planStore!}
              planHandoff={planHandoff}
              inspector={inspector}
              fileBuffers={fileBuffers}
              registerGuard={registerGuard}
              subscriptionCoordinator={subscriptionCoordinator}
              pendingOperations={activePendingOps}
              activeCoreInstanceId={activeCoreInstanceId}
              onNew={create}
              onSessionUpserted={onSessionUpserted}
              onSessionMissing={onSessionMissing}
              onFork={child => {
                onSessionUpserted(child)
                onSelectSession(workspaceId, child.session_id)
              }}
              onSelectSession={sid => onSelectSession(workspaceId, sid)}
              onSettings={onSettings}
              onWorkflowEdit={onWorkflowEdit}
              onNavigate={onNavigate}
              onPauseTurn={onPauseTurn}
            />
          </AppErrorBoundary>
        ) : initialChecking ? (
          <>
            <header className="chat-session-header">
              <div className="chat-session-header-start">
                <ShellSidebarToggle />
                <div className="chat-session-title">
                  <h2>{workspaceName || '对话'}</h2>
                </div>
              </div>
            </header>
            <p className="p-6" role="status">正在加载会话…</p>
          </>
        ) : initialFailed ? (
          <>
            <header className="chat-session-header">
              <div className="chat-session-header-start">
                <ShellSidebarToggle />
                <div className="chat-session-title">
                  <h2>{workspaceName || '对话'}</h2>
                </div>
              </div>
            </header>
            <div className="chat-empty">
              <h2>无法读取会话列表</h2>
              <p>检查连接后重试，或先创建一条本地草稿。</p>
              <div className="flex flex-wrap justify-center gap-2">
                <button type="button" className="editor-button" onClick={() => setInitialRetryTick(t => t + 1)}>
                  重试
                </button>
                <button type="button" className="editor-button" onClick={() => void create()}>
                  新建本地草稿
                </button>
              </div>
            </div>
          </>
        ) : (
          <DraftSession
            onNavigate={onNavigate}
            key={`${workspaceId}:${fallbackDraftId}`}
            client={client}
            workspace={workspaceId}
            workspaceName={workspaceName}
            draftId={fallbackDraftId}
            capabilities={capabilities}
            drafts={drafts}
            storage={safeStorage}
            registerGuard={registerGuard}
            onPersistSession={persistSession}
            onSelectSession={(sid, draftId) => {
              if (draftId !== undefined) planHandoff.current = { workspaceId, sessionId: sid, draftId }
              onSelectSession(workspaceId, sid)
            }}
            onSessionUpserted={onSessionUpserted}
            onSettings={onSettings}
          />
        )}
      </div>
    </main>
  )
}
