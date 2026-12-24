import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { ApiClient, type WorkspaceList } from './api/client'
import { NavigationStore } from './state/navigation'
import { SidebarStore } from './state/sidebar'
import { SyncStore } from './state/sync'
import { WorkspaceSubscriptionCoordinator } from './state/workspaceSubscriptions'
import { AppShell, type BootStatusView } from './views/AppShell'
import { applyTheme, persistTheme, readStoredTheme, type Theme } from './state/theme'
import type { SessionWire } from './api/types'
import { isLocalDraft, newLocalDraftId, pendingPlanningDraft } from './state/localDraft'
import { DraftStorage } from './state/chat'
import { PendingOperationsStore } from './state/pendingOperations'
import { createBrowserSafeStorage, type SafeStorage } from './state/storage'

type BootState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'empty' }
  | { status: 'needs-selection'; reason: string; unavailableWorkspaceId: string | null }
  | { status: 'ready'; workspaceId: string }

function clearSessionWorkspaceKeys(storage: SafeStorage) {
  const keys: string[] = []
  for (let i = 0; i < storage.length; i += 1) {
    const key = storage.key(i)
    if (key && (key === 'morrow.workspace' || key.startsWith('morrow.selected.'))) {
      keys.push(key)
    }
  }
  for (const key of keys) storage.removeItem(key)
}

/** Start the local GUI without a browser session token. */
export default function App() {
  const [localStorageSafe] = useState(() => createBrowserSafeStorage('local'))
  const [theme, setTheme] = useState<Theme>(() => readStoredTheme(localStorageSafe))

  useEffect(() => {
    applyTheme(theme)
    persistTheme(theme, localStorageSafe)
  }, [theme, localStorageSafe])

  return <BootedApp theme={theme} onThemeChange={setTheme} localStorageSafe={localStorageSafe} />
}

function BootedApp({
  theme,
  onThemeChange,
  localStorageSafe,
}: {
  theme: Theme
  onThemeChange: (theme: Theme) => void
  localStorageSafe: SafeStorage
}) {
  const [sessionStorageSafe] = useState(() => createBrowserSafeStorage('session'))
  const sessionStorageStatus = useSyncExternalStore(
    sessionStorageSafe.subscribe,
    sessionStorageSafe.getStatus,
  )
  const localStorageStatus = useSyncExternalStore(
    localStorageSafe.subscribe,
    localStorageSafe.getStatus,
  )

  const [rootClient] = useState(() => new ApiClient({ baseUrl: '', token: '' }))
  const [sidebarStore] = useState(() => new SidebarStore(rootClient, { storage: localStorageSafe }))
  const [subscriptionCoordinator] = useState(() => new WorkspaceSubscriptionCoordinator())
  const [pendingOperations] = useState(
    () => new PendingOperationsStore({ storage: sessionStorageSafe }),
  )
  const pendingOpsSnapshot = useSyncExternalStore(
    pendingOperations.subscribe,
    pendingOperations.getSnapshot,
    pendingOperations.getSnapshot,
  )
  const [navigation] = useState(() => new NavigationStore())
  useEffect(() => navigation.start(), [navigation])

  const [boot, setBoot] = useState<BootState>({ status: 'loading' })
  const [bootTick, setBootTick] = useState(0)
  const [instanceNotice, setInstanceNotice] = useState<string | null>(null)
  const [bindingEpochByWorkspace, setBindingEpochByWorkspace] = useState<Record<string, number>>({})
  const lastKnownBindingRef = useRef<
    Record<string, { coreInstanceId: string | null; path: string; serverEpoch?: number }>
  >({})
  const bootForceRef = useRef(false)
  const runtimeCoreRef = useRef<string | null>(null)
  const [activeCoreInstanceId, setActiveCoreInstanceId] = useState<string | null>(null)
  const activeWorkspaceRef = useRef<string | null>(null)
  const workspaceEnterEpochRef = useRef(0)
  const selectionSeqRef = useRef(0)

  const activeWorkspaceId = boot.status === 'ready' ? boot.workspaceId : null
  if (activeWorkspaceRef.current !== activeWorkspaceId) {
    workspaceEnterEpochRef.current += 1
    activeWorkspaceRef.current = activeWorkspaceId
  }
  useEffect(() => {
    subscriptionCoordinator.setActiveWorkspace(activeWorkspaceId)
    sidebarStore.setActiveWorkspace(activeWorkspaceId)
  }, [subscriptionCoordinator, sidebarStore, activeWorkspaceId])

  // Selected session per workspace; the sidebar tree writes it so a single
  // click can switch workspace AND session in one step.
  const [selectedByWorkspace, setSelectedByWorkspace] = useState<Record<string, string>>({})
  const selectedByWorkspaceRef = useRef(selectedByWorkspace)
  selectedByWorkspaceRef.current = selectedByWorkspace
  const selectionVersionRef = useRef<Record<string, number>>({})

  useEffect(() => {
    let alive = true
    const force = bootForceRef.current
    bootForceRef.current = false
    setBoot({ status: 'loading' })

    void Promise.all([sidebarStore.fetchWorkspaces({ force }), rootClient.meta()]).then(
      ([list, meta]) => {
        if (!alive) return
        const nextCore = meta.instance_id || null
        const prevStoredCore = sessionStorageSafe.getItem('morrow.core')
        const prevRuntimeCore = runtimeCoreRef.current
        const switchedInstance =
          (prevRuntimeCore !== null && nextCore !== null && prevRuntimeCore !== nextCore) ||
          (prevStoredCore !== null && nextCore !== null && prevStoredCore !== nextCore)
        const sameCore = Boolean(nextCore && prevStoredCore === nextCore)

        if (switchedInstance) {
          clearSessionWorkspaceKeys(sessionStorageSafe)
          setSelectedByWorkspace({})
          selectionVersionRef.current = {}
          lastKnownBindingRef.current = {}
          setBindingEpochByWorkspace({})
          subscriptionCoordinator.reset()
          if (prevRuntimeCore !== null) {
            sidebarStore.resetForInstance(list)
          }
        }

        const saved = sameCore && !switchedInstance ? sessionStorageSafe.getItem('morrow.workspace') : null
        if (!sameCore) sessionStorageSafe.removeItem('morrow.workspace')
        if (nextCore) sessionStorageSafe.setItem('morrow.core', nextCore)
        runtimeCoreRef.current = nextCore
        setActiveCoreInstanceId(nextCore)

        if (list.items.length === 0) {
          setBoot({ status: 'empty' })
          return
        }

        const target = saved ?? (meta.workspace_id || null)
        if (target) {
          const matched = list.items.find(w => w.workspace_id === target)
          if (matched && matched.available) {
            setBoot({ status: 'ready', workspaceId: matched.workspace_id })
            return
          }
          // Restored or default selection points to an unavailable or missing
          // workspace: present choices rather than silently switching projects.
          const reason = matched
            ? `上次打开的工作区「${matched.display_name}」当前目录不可用，请选择其他工作区或重连目录。`
            : '上次打开的工作区已不在列表中，请选择可用工作区或重新登记目录。'
          setBoot({
            status: 'needs-selection',
            reason,
            unavailableWorkspaceId: matched ? matched.workspace_id : target,
          })
          return
        }

        setBoot({
          status: 'needs-selection',
          reason: '请选择要打开的工作区。',
          unavailableWorkspaceId: null,
        })
      },
      () => {
        if (!alive) return
        setBoot({
          status: 'error',
          message: '无法确认 Core 状态或工作区列表，请检查服务后重试。',
        })
      },
    )

    return () => { alive = false }
  }, [rootClient, sidebarStore, sessionStorageSafe, bootTick])

  const retryBoot = useCallback(() => {
    bootForceRef.current = true
    setBootTick(t => t + 1)
  }, [])

  const applyWorkspaceSelection = useCallback((id: string) => {
    if (!id) {
      sessionStorageSafe.removeItem('morrow.workspace')
      const items = sidebarStore.getState().workspaces
      setBoot(
        items.length === 0
          ? { status: 'empty' }
          : {
              status: 'needs-selection',
              reason: '请选择要打开的工作区。',
              unavailableWorkspaceId: null,
            },
      )
      return
    }
    sessionStorageSafe.setItem('morrow.workspace', id)
    setBoot({ status: 'ready', workspaceId: id })
  }, [sessionStorageSafe, sidebarStore])

  /**
   * Check chat draft storage before navigation commits a page change.
   * Then resolve the navigation store's save/discard guard.
   */
  const selectSession = useCallback(async (wsId: string, sid: string) => {
    const seq = ++selectionSeqRef.current
    if (!window.dispatchEvent(new Event('morrow:before-workspace-switch', { cancelable: true }))) {
      return false
    }
    const allowed = navigation.getState().location.kind === 'chat'
      ? await navigation.confirmLeave()
      : await navigation.navigate({ kind: 'chat' })
    if (!allowed || seq !== selectionSeqRef.current) return false
    setInstanceNotice(null)
    selectionVersionRef.current[wsId] = (selectionVersionRef.current[wsId] ?? 0) + 1
    const origin = new DraftStorage(sessionStorageSafe).readDraft(wsId, sid).origin
    const selection = pendingPlanningDraft(wsId, sid, sessionStorageSafe) ??
      (origin && isLocalDraft(origin) ? origin : sid)
    sessionStorageSafe.setItem(`morrow.selected.${wsId}`, selection)
    setSelectedByWorkspace(current => ({ ...current, [wsId]: selection }))
    if (wsId !== activeWorkspaceId) applyWorkspaceSelection(wsId)
    return true
  }, [navigation, sessionStorageSafe, activeWorkspaceId, applyWorkspaceSelection])

  const selectWorkspace = useCallback(async (id: string) => {
    const seq = ++selectionSeqRef.current
    if (!window.dispatchEvent(new Event('morrow:before-workspace-switch', { cancelable: true }))) {
      return false
    }
    const allowed = navigation.getState().location.kind === 'patch'
      ? await navigation.navigate({ kind: 'chat' })
      : await navigation.confirmLeave()
    if (!allowed || seq !== selectionSeqRef.current) return false
    setInstanceNotice(null)
    applyWorkspaceSelection(id)
    return true
  }, [navigation, applyWorkspaceSelection])

  const handleWorkspaceRemoved = useCallback((updated: WorkspaceList, removedId: string) => {
    sessionStorageSafe.removeItem('morrow.workspace')
    sessionStorageSafe.removeItem(`morrow.selected.${removedId}`)
    setSelectedByWorkspace(current => {
      if (!(removedId in current)) return current
      const next = { ...current }
      delete next[removedId]
      return next
    })
    if (activeWorkspaceRef.current === removedId) {
      setInstanceNotice(null)
      setBoot(
        updated.items.length === 0
          ? { status: 'empty' }
          : {
              status: 'needs-selection',
              reason: '当前工作区已从列表移除，请选择其他项目或打开新目录。',
              unavailableWorkspaceId: null,
            },
      )
    }
  }, [sessionStorageSafe])

  const handleSessionMissing = useCallback((wsId: string, sid: string) => {
    sessionStorageSafe.removeItem(`morrow.selected.${wsId}`)
    setSelectedByWorkspace(current => {
      if (current[wsId] !== sid) return current
      const next = { ...current }
      delete next[wsId]
      return next
    })
    setInstanceNotice('原选中的对话已不存在或无权访问，已清除无效选择。')
  }, [sessionStorageSafe])

  /** Start a browser-only draft. No Core call is made until its first send. */
  const startDraft = useCallback(async (wsId: string) => {
    return selectSession(wsId, newLocalDraftId())
  }, [selectSession])

  /** Persist a Session on first Prompt submission. */
  const createSession = useCallback(async (wsId: string, key?: string): Promise<SessionWire> => {
    // Keep a just-created row out of the sidebar until its first Prompt is
    // accepted; a failed send must not look like a real empty conversation.
    return sidebarStore.createSession(wsId, { upsert: false, key })
  }, [sidebarStore])

  const sidebarState = useSyncExternalStore(sidebarStore.subscribe, sidebarStore.getState)

  useEffect(() => {
    const coreId = activeCoreInstanceId
    const updates: Record<string, number> = {}
    for (const item of sidebarState.workspaces) {
      const prev = lastKnownBindingRef.current[item.workspace_id]
      if (!prev || prev.coreInstanceId !== coreId) {
        lastKnownBindingRef.current[item.workspace_id] = {
          coreInstanceId: coreId,
          path: item.path,
          serverEpoch: item.binding_epoch,
        }
        continue
      }
      const pathChanged = prev.path !== item.path
      const serverEpochChanged =
        item.binding_epoch !== undefined &&
        prev.serverEpoch !== undefined &&
        prev.serverEpoch !== item.binding_epoch
      if (pathChanged || serverEpochChanged) {
        lastKnownBindingRef.current[item.workspace_id] = {
          coreInstanceId: coreId,
          path: item.path,
          serverEpoch: item.binding_epoch,
        }
        updates[item.workspace_id] = 1
      }
    }
    if (Object.keys(updates).length > 0) {
      setBindingEpochByWorkspace(current => {
        const next = { ...current }
        for (const [wid, delta] of Object.entries(updates)) {
          next[wid] = (next[wid] ?? 0) + delta
        }
        return next
      })
    }
  }, [sidebarState.workspaces, activeCoreInstanceId])

  const activeBindingEpoch = activeWorkspaceId ? (bindingEpochByWorkspace[activeWorkspaceId] ?? 0) : 0

  // Build workspace-scoped ApiClient + SyncStore only when a workspace is active,
  // while keeping AppShell mounted across boot transitions so settings state survives.
  const workspaceRuntime = useMemo(() => {
    if (!activeWorkspaceId) return null
    const client = new ApiClient({ baseUrl: '', token: '', workspaceId: activeWorkspaceId })
    const store = new SyncStore({
      client,
      token: '',
      refreshDirectory: initial =>
        initial ? sidebarStore.ensureLoaded() : sidebarStore.syncWorkspace(activeWorkspaceId),
    })
    const initialSession = async () => {
      const initiatedCore = runtimeCoreRef.current
      const initiatedWorkspace = activeWorkspaceId
      const initiatedEnterEpoch = workspaceEnterEpochRef.current
      const initiatedVersion = selectionVersionRef.current[activeWorkspaceId] ?? 0
      const resolved = await sidebarStore.firstActiveSession(activeWorkspaceId)
      if (
        runtimeCoreRef.current !== initiatedCore ||
        activeWorkspaceRef.current !== initiatedWorkspace ||
        workspaceEnterEpochRef.current !== initiatedEnterEpoch ||
        (selectionVersionRef.current[initiatedWorkspace] ?? 0) !== initiatedVersion ||
        selectedByWorkspaceRef.current[initiatedWorkspace] !== undefined ||
        sessionStorageSafe.getItem(`morrow.selected.${initiatedWorkspace}`) !== null
      ) {
        return null
      }
      return resolved
    }
    return { workspaceId: activeWorkspaceId, bindingEpoch: activeBindingEpoch, client, store, initialSession }
  }, [activeWorkspaceId, activeBindingEpoch, sidebarStore, sessionStorageSafe])

  useEffect(() => {
    if (!workspaceRuntime) return
    const unregisterSync = subscriptionCoordinator.registerSync(workspaceRuntime.workspaceId, workspaceRuntime.store)
    void workspaceRuntime.store.start()
    return () => {
      unregisterSync()
      workspaceRuntime.store.stop()
    }
  }, [workspaceRuntime, subscriptionCoordinator])

  /**
   * First-visit session resolution: updates ONLY the candidate session for that
   * workspace without triggering navigate(chat), leave confirmation, or focus theft.
   */
  const resolveInitialSession = useCallback((wsId: string, sid: string | null) => {
    if (sid === null) return
    if (activeWorkspaceRef.current !== wsId) return
    if (
      selectedByWorkspaceRef.current[wsId] !== undefined ||
      sessionStorageSafe.getItem(`morrow.selected.${wsId}`) !== null
    ) {
      return
    }
    sessionStorageSafe.setItem(`morrow.selected.${wsId}`, sid)
    setSelectedByWorkspace(current => (current[wsId] !== undefined ? current : { ...current, [wsId]: sid }))
  }, [sessionStorageSafe])

  const persistenceNotices = [
    sessionStorageStatus.scopeNotice,
    localStorageStatus.scopeNotice,
    pendingOpsSnapshot.storageRiskNotice,
    instanceNotice,
  ].filter((msg): msg is string => Boolean(msg))
  const persistenceNotice = persistenceNotices.length > 0 ? persistenceNotices.join(' ') : null

  const bootView: BootStatusView = useMemo(() => ({
    status: boot.status,
    errorMessage: boot.status === 'error' ? boot.message : undefined,
    selectionReason: boot.status === 'needs-selection' ? boot.reason : undefined,
    unavailableWorkspaceId: boot.status === 'needs-selection' ? boot.unavailableWorkspaceId : null,
    workspaces: sidebarState.workspaces,
    onRetryBoot: retryBoot,
  }), [boot, sidebarState.workspaces, retryBoot])

  const selectedSessionId = activeWorkspaceId
    ? (selectedByWorkspace[activeWorkspaceId] ?? sessionStorageSafe.getItem(`morrow.selected.${activeWorkspaceId}`))
    : null

  return (
    <div className="app-root">
      <AppShell
        workspaceId={activeWorkspaceId}
        bindingEpoch={activeBindingEpoch}
        subscriptionCoordinator={subscriptionCoordinator}
        activeCoreInstanceId={activeCoreInstanceId}
        pendingOperations={pendingOperations}
        client={workspaceRuntime?.client ?? rootClient}
        store={workspaceRuntime?.store ?? null}
        sidebarStore={sidebarStore}
        navigation={navigation}
        selectedSessionId={selectedSessionId}
        storage={sessionStorageSafe}
        persistenceNotice={persistenceNotice}
        boot={bootView}
        initialSession={workspaceRuntime?.initialSession}
        onInitialSession={resolveInitialSession}
        onSelectSession={selectSession}
        onSwitchWorkspace={selectWorkspace}
        onWorkspaceRemoved={handleWorkspaceRemoved}
        onSessionMissing={handleSessionMissing}
        onCreateSession={startDraft}
        onPersistSession={createSession}
        theme={theme}
        onThemeChange={onThemeChange}
      />
    </div>
  )
}
