import { createPortal } from 'react-dom'
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import {
  ApiError,
  formatApiError,
  isAmbiguousApiError,
  type ApiClient,
  type DirectoryListing,
  type WorkspaceEntry,
  type WorkspaceList,
  type WorkspaceResolutionPreview,
} from '../api/client'
import {
  PendingOperationsStore,
  type PendingWorkspaceOpKind,
  type PendingWorkspaceOperation,
} from '../state/pendingOperations'
import type { SidebarStore } from '../state/sidebar'
import type { WorkspaceSubscriptionCoordinator } from '../state/workspaceSubscriptions'
import { commandId } from './lib/editor'

const WORKSPACE_OP_LABELS: Record<PendingWorkspaceOpKind, string> = {
  register_open: '打开已有文件夹',
  register_create: '新建项目文件夹',
  relink: '重连工作区路径',
  remove: '从列表移除工作区',
}

const BUSY_REASON_TEXT: Record<string, string> = {
  another_writer: '工作区正被另一写入者占用，请关闭占用后重试。',
  active_chat_run: '存在运行中对话任务，请等待或停止后再试。',
  active_workflow_run: '存在运行中工作流任务，请取消或等待后再试。',
  attachment_job: '存在处理中附件，请等待完成后再试。',
  planning_job: '存在进行中规划任务，请取消或等待后再试。',
  running_process: '存在运行中后台进程，请先停止后再试。',
  desktop_session: '存在活动桌面会话，请先关闭后再试。',
  chat_subscription: '聊天连接未释放，请切换或关闭占用标签页后重试。',
  event_subscription: '事件订阅未释放，请切换或关闭占用标签页后重试。',
  maintenance: '数据目录维护中，请稍后重试。',
}

function apiReason(err: unknown): unknown {
  return err instanceof ApiError ? err.details?.reason : undefined
}

function initialWsList(sidebarStore?: SidebarStore): WorkspaceList {
  const s = sidebarStore?.getState()
  return s?.workspacesLoaded ? { items: s.workspaces, revision: s.workspacesRevision } : { items: [], revision: 0 }
}

function fetchWsList(client: ApiClient, sidebarStore?: SidebarStore, force = false): Promise<WorkspaceList> {
  return sidebarStore ? sidebarStore.fetchWorkspaces({ force }) : client.workspaces()
}

function manualWsPayload(op: PendingWorkspaceOperation, path: string, name: string): Record<string, unknown> {
  if (op.operation === 'remove') return { command_id: op.commandId, expected_revision: op.expectedRevision }
  if (op.operation === 'relink') return { command_id: op.commandId, expected_revision: op.expectedRevision, path }
  return { command_id: op.commandId, action: op.operation === 'register_create' ? 'create' : 'open', path, ...(op.operation === 'register_create' ? { name } : {}) }
}

function formatWorkspaceActionError(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    const reasons = err.details?.reasons
    if (Array.isArray(reasons) && reasons.length > 0) {
      const parts: string[] = []
      for (const item of reasons) {
        if (item && typeof item === 'object' && typeof (item as { code?: unknown }).code === 'string') {
          const rec = item as Record<string, unknown>
          const code = rec.code as string
          if (code === 'queued_inputs') {
            parts.push(typeof rec.count === 'number' ? `存在 ${rec.count} 条排队待处理输入，请先撤回或处理后再试。` : '存在排队待处理输入，请先处理后再试。')
          } else if (BUSY_REASON_TEXT[code]) {
            parts.push(BUSY_REASON_TEXT[code])
          }
        }
      }
      if (parts.length > 0) return parts.join(' ')
    }
    if (err.details?.reason === 'create_resolution_changed') {
      return '目录已创建，但实际项目根或归属与预览时不同；请核对后从已有目录打开。'
    }
    return formatApiError(err, fallback)
  }
  return err instanceof Error ? err.message : fallback
}

function runWorkspaceLeaveGuards(confirmLeave?: () => Promise<boolean>): Promise<boolean> {
  if (!window.dispatchEvent(new Event('morrow:before-workspace-switch', { cancelable: true }))) return Promise.resolve(false)
  return confirmLeave ? confirmLeave() : Promise.resolve(true)
}

function guardLeave(confirmLeave: (() => Promise<boolean>) | undefined, run: () => void) {
  if (!window.dispatchEvent(new Event('morrow:before-workspace-switch', { cancelable: true }))) return
  if (!confirmLeave) { run(); return }
  void confirmLeave().then(ok => { if (ok) run() })
}

/**
 * The full-page boot surface switcher plus the "打开项目文件夹" dialog behind it.
 */
export function WorkspaceManager({
  client,
  sidebarStore,
  selected,
  onSelect,
  onWorkspaceRemoved,
  subscriptionCoordinator,
  activeCoreInstanceId = null,
  pendingOperations,
  onManaging,
  confirmLeave,
}: {
  client: ApiClient
  sidebarStore?: SidebarStore
  selected: string | null
  onSelect: (id: string) => void | Promise<boolean>
  onWorkspaceRemoved?: (updated: WorkspaceList, removedId: string) => void
  subscriptionCoordinator?: WorkspaceSubscriptionCoordinator
  activeCoreInstanceId?: string | null
  pendingOperations?: PendingOperationsStore
  onManaging?: (open: boolean) => void
  confirmLeave?: () => Promise<boolean>
}) {
  const [open, setOpen] = useState(false)
  const [list, setList] = useState<WorkspaceList>(() => initialWsList(sidebarStore))
  const [error, setError] = useState<string | null>(null)
  const [switching, setSwitching] = useState(false)
  const chooseSeq = useRef(0)

  const load = useCallback(async (force = false) => {
    const value = await fetchWsList(client, sidebarStore, force)
    setList(value)
    return value
  }, [client, sidebarStore])

  useEffect(() => {
    void load(false).catch(e => setError((e as Error).message))
  }, [load])

  const choose = (id: string) => {
    const seq = ++chooseSeq.current
    guardLeave(confirmLeave, () => {
      if (seq !== chooseSeq.current) return
      setSwitching(true)
      void load(true)
        .then(value =>
          client.manageWorkspace(id, 'open', {
            command_id: commandId('workspace_open'),
            expected_revision: value.revision,
          }),
        )
        .then(
          () => {
            if (seq === chooseSeq.current) void onSelect(id)
          },
          e => {
            if (seq === chooseSeq.current) setError((e as Error).message)
          },
        )
        .finally(() => {
          if (seq === chooseSeq.current) setSwitching(false)
        })
    })
  }

  const toggle = () => {
    guardLeave(confirmLeave, () => {
      const next = !open
      setOpen(next)
      onManaging?.(next)
      void load(true).catch(e => setError((e as Error).message))
    })
  }

  return (
    <div className="workspace-manager">
      <div className="workspace-switcher">
        <label className="workspace-select-label">
          项目文件夹{' '}
          <select
            aria-label="选择工作区"
            disabled={switching}
            value={selected ?? ''}
            onChange={e => choose(e.target.value)}
          >
            <option value="" disabled>
              选择工作区
            </option>
            {list.items.map(w => (
              <option key={w.workspace_id} value={w.workspace_id}>
                {w.display_name}
                {w.available ? '' : '（目录失效）'}
              </option>
            ))}
          </select>
        </label>
        <button className="editor-button" onClick={toggle}>
          {open ? '返回对话' : '打开项目文件夹'}
        </button>
        {error && !open && <span role="alert">{error}</span>}
      </div>
      <WorkspaceManagerDialog
        client={client}
        sidebarStore={sidebarStore}
        selected={selected}
        onSelect={onSelect}
        onWorkspaceRemoved={onWorkspaceRemoved}
        subscriptionCoordinator={subscriptionCoordinator}
        activeCoreInstanceId={activeCoreInstanceId}
        pendingOperations={pendingOperations}
        confirmLeave={confirmLeave}
        open={open}
        onClose={() => {
          setOpen(false)
          onManaging?.(false)
        }}
      />
    </div>
  )
}

function joinFolderPath(parent: string, child: string): string {
  const cleanParent = parent.trim()
  const cleanChild = child.trim()
  if (!cleanParent) return cleanChild
  if (!cleanChild) return cleanParent
  const sep = cleanParent.includes('\\') && !cleanParent.includes('/') ? '\\' : '/'
  return `${cleanParent.replace(/[\\/]+$/, '')}${sep}${cleanChild}`
}

/**
 * Open/manage project folder dialog. Controlled via `open`/`onClose`.
 * - Shows recent projects and directory selection clearly.
 * - Focuses the path input immediately when there are no recent projects.
 * - Shows the target path & persistent registration impact before confirming;
 *   cancelling never registers or mutates anything.
 * - Explains unreachable/empty browse locations with actionable fallback steps.
 */
export function WorkspaceManagerDialog({
  client,
  sidebarStore,
  selected,
  onSelect,
  onWorkspaceRemoved,
  subscriptionCoordinator,
  activeCoreInstanceId = null,
  pendingOperations,
  confirmLeave,
  open,
  onClose,
  initialTarget = null,
  onChange,
}: {
  client: ApiClient
  sidebarStore?: SidebarStore
  selected: string | null
  onSelect: (id: string) => void | Promise<boolean>
  onWorkspaceRemoved?: (updated: WorkspaceList, removedId: string) => void
  subscriptionCoordinator?: WorkspaceSubscriptionCoordinator
  activeCoreInstanceId?: string | null
  pendingOperations?: PendingOperationsStore
  confirmLeave?: () => Promise<boolean>
  open: boolean
  onClose: () => void
  initialTarget?: string | null
  onChange?: () => void
}) {
  const [fallbackPendingOps] = useState(() => pendingOperations ?? new PendingOperationsStore())
  const activePendingOps = pendingOperations ?? fallbackPendingOps
  const pendingSnap = useSyncExternalStore(
    activePendingOps.subscribe,
    activePendingOps.getSnapshot,
    activePendingOps.getSnapshot,
  )
  const coreInstanceId = activeCoreInstanceId ?? 'unknown'
  const prevTargetCtx = useRef<{ coreId: string; selected: string | null } | null>(null)
  useEffect(() => {
    const prev = prevTargetCtx.current
    prevTargetCtx.current = { coreId: coreInstanceId, selected }
    if (prev && (prev.coreId !== coreInstanceId || prev.selected !== selected)) {
      activePendingOps.supersedeOtherTargets({
        coreInstanceId,
        ...(selected ? { keepWorkspaceId: selected } : {}),
      })
    }
  }, [activePendingOps, coreInstanceId, selected])

  const dialog = useRef<HTMLDialogElement>(null)
  const pathInputRef = useRef<HTMLInputElement>(null)
  const [list, setList] = useState<WorkspaceList>(() => initialWsList(sidebarStore))
  const [listLoaded, setListLoaded] = useState(() => Boolean(sidebarStore?.getState().workspacesLoaded))
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [createdFolderFallback, setCreatedFolderFallback] = useState<string | null>(null)
  const [reconcileRetry, setReconcileRetry] = useState<(() => Promise<void>) | null>(null)
  const [browseFeedback, setBrowseFeedback] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [path, setPath] = useState('')
  const [name, setName] = useState('')
  const [mode, setMode] = useState<'open' | 'create'>('open')
  const [directory, setDirectory] = useState<DirectoryListing>({})
  const [target, setTarget] = useState<WorkspaceEntry | null>(null)
  const [displayName, setDisplayName] = useState('')
  const [preview, setPreview] = useState<WorkspaceResolutionPreview | null>(null)
  const [previewPending, setPreviewPending] = useState(false)
  const [relinkPreview, setRelinkPreview] = useState<WorkspaceResolutionPreview | null>(null)
  const resolveSeq = useRef(0)
  const relinkSeq = useRef(0)

  const load = useCallback(async (force = false) => {
    const value = await fetchWsList(client, sidebarStore, force)
    setList(value)
    setListLoaded(true)
    return value
  }, [client, sidebarStore])

  const trimmedPath = path.trim()
  const trimmedName = name.trim()

  const requestResolve = useCallback(async (
    req: { action: 'open' | 'create' | 'relink'; path: string; name?: string; workspace_id?: string },
  ): Promise<WorkspaceResolutionPreview | null> => {
    if (typeof client.resolveWorkspace !== 'function') return null
    return client.resolveWorkspace(req)
  }, [client])

  useEffect(() => {
    const enabled = open && Boolean(trimmedPath) && (mode !== 'create' || Boolean(trimmedName))
    if (!enabled || typeof client.resolveWorkspace !== 'function') {
      setPreview(null); setPreviewPending(false); return
    }
    const seq = ++resolveSeq.current
    setPreviewPending(true)
    const t = window.setTimeout(() => {
      void requestResolve({ action: mode, path: trimmedPath, ...(mode === 'create' ? { name: trimmedName } : {}) }).then(
        res => { if (seq === resolveSeq.current) { setPreview(res); setPreviewPending(false) } },
        () => { if (seq === resolveSeq.current) { setPreview(null); setPreviewPending(false) } },
      )
    }, 120)
    return () => window.clearTimeout(t)
  }, [open, client, mode, trimmedPath, trimmedName, list.revision, requestResolve])

  useEffect(() => {
    if (!open || !target || !trimmedPath || typeof client.resolveWorkspace !== 'function') { setRelinkPreview(null); return }
    const seq = ++relinkSeq.current
    const t = window.setTimeout(() => {
      void requestResolve({ action: 'relink', path: trimmedPath, workspace_id: target.workspace_id }).then(
        res => { if (seq === relinkSeq.current) setRelinkPreview(res) },
        () => { if (seq === relinkSeq.current) setRelinkPreview(null) },
      )
    }, 120)
    return () => window.clearTimeout(t)
  }, [open, client, target, trimmedPath, list.revision, requestResolve])

  const focusPathInputIfEmpty = useCallback((items: WorkspaceEntry[]) => {
    if (items.length > 0 || initialTarget) return
    requestAnimationFrame(() => {
      const el = pathInputRef.current
      if (!el || !dialog.current) return
      const active = document.activeElement
      if (!active || active === document.body || active === dialog.current || dialog.current.contains(active)) {
        if (active !== el && !(active instanceof HTMLInputElement)) {
          el.focus()
        }
      }
    })
  }, [initialTarget])

  const applyRemovedWorkspace = useCallback(
    (updated: WorkspaceList, removedId: string) => {
      setTarget(null)
      setList(updated)
      setListLoaded(true)
      onChange?.()
      if (selected === removedId) {
        if (onWorkspaceRemoved) onWorkspaceRemoved(updated, removedId)
        else void onSelect('')
      }
    },
    [onChange, onSelect, onWorkspaceRemoved, selected],
  )

  const reconcilePendingWorkspaceOp = useCallback(
    async (op: PendingWorkspaceOperation, overridePayload?: Record<string, unknown>): Promise<boolean> => {
      setBusy(true)
      setError(null)
      try {
        const res = await activePendingOps.reconcileWorkspaceOp(
          client,
          op,
          coreInstanceId,
          overridePayload,
        )
        if (res.status === 'confirmed') {
          activePendingOps.clearWorkspaceOp(op)
          if (
            op.operation === 'remove' &&
            op.workspaceId &&
            !res.workspaces.items.some(w => w.workspace_id === op.workspaceId)
          ) {
            applyRemovedWorkspace(res.workspaces, op.workspaceId)
            setNotice(`已移除工作区（${op.workspaceId}）。`)
            return true
          }
          setList(res.workspaces)
          setListLoaded(true)
          if (res.workspace) {
            setTarget(res.workspace)
            onChange?.()
            setNotice(`已确认工作区「${res.workspace.display_name}」。`)
          } else {
            setNotice('已确认回执；请核对列表。')
          }
          return true
        }
        if (res.status === 'mismatched') {
          activePendingOps.clearWorkspaceOp(op)
          setError('回执参数不匹配，请加载列表核对。')
          return false
        }
        setList(res.workspaces)
        setListLoaded(true)
        setNotice(
          res.status === 'instance_changed_reconcile_list'
            ? 'Core 已切换；请刷新列表核对。'
            : res.status === 'needs_path_reselection'
              ? '刷新后路径参数已清除；请刷新列表或重输路径核对回执。'
              : '未查询到完成回执；请核对列表后决定是否重试。',
        )
        return false
      } catch (e) {
        setError(formatWorkspaceActionError(e, '核对回执失败'))
        return false
      } finally {
        setBusy(false)
      }
    },
    [activePendingOps, applyRemovedWorkspace, client, coreInstanceId, onChange],
  )

  useEffect(() => {
    if (!open) {
      dialog.current?.close()
      return
    }
    setError(null)
    setNotice(null)
    setCreatedFolderFallback(null)
    setReconcileRetry(null)
    setBrowseFeedback(null)
    dialog.current?.showModal()
    if (listLoaded && list.items.length === 0) {
      focusPathInputIfEmpty(list.items)
    }
    void load(false)
      .then(value => {
        const entry = initialTarget ? value.items.find(w => w.workspace_id === initialTarget) : null
        if (entry) {
          setTarget(entry)
          setDisplayName(entry.display_name)
          setPath(entry.path)
        } else {
          focusPathInputIfEmpty(value.items)
        }
      })
      .catch(e => setError(formatWorkspaceActionError(e, '无法加载工作区列表')))
    const sameInstancePending = activePendingOps
      .listWorkspaceManagementOps(coreInstanceId)
      .find(op => Boolean(activePendingOps.getTransientWorkspacePayload(op)))
    if (sameInstancePending && typeof client.workspaceCommandReceipt === 'function') {
      void reconcilePendingWorkspaceOp(sameInstancePending)
    }
    return () => {
      dialog.current?.close()
    }
    // Reopening re-runs the open sequence; initialTarget is read at open time.
  }, [open])

  const action = async (fn: () => Promise<void>) => {
    setBusy(true)
    setError(null)
    setNotice(null)
    setCreatedFolderFallback(null)
    setReconcileRetry(null)
    try {
      await fn()
      await load(true)
      onChange?.()
    } catch (e) {
      setError(formatWorkspaceActionError(e, '操作失败，请重试'))
      await load(true).catch(() => {})
    } finally {
      setBusy(false)
    }
  }

  const commitSelect = async (id: string): Promise<boolean> => {
    const result = await onSelect(id)
    return result !== false
  }

  const browse = (value?: string) => {
    setBusy(true)
    setError(null)
    setBrowseFeedback(null)
    void client.directories(value).then(
      result => {
        setDirectory(result)
        if (result.path) setPath(result.path)
        const hasRoots = Boolean(result.roots && result.roots.length > 0)
        const hasItems = Boolean(result.items && result.items.length > 0)
        if (!hasRoots && !hasItems && !result.path) {
          setBrowseFeedback('当前没有可浏览的目录入口，可在上方输入完整路径。')
        } else if (result.path && !hasItems) {
          setBrowseFeedback('暂无子文件夹；可直接打开或返回上级。')
        }
      },
      cause => {
        setBrowseFeedback(`无法浏览：${formatApiError(cause, '路径不存在或无权限')}，可输入完整路径。`)
      },
    ).finally(() => {
      setBusy(false)
    })
  }

  const openRecent = (workspace: WorkspaceEntry) => {
    if (!workspace.available) {
      setTarget(workspace)
      setDisplayName(workspace.display_name)
      setPath(workspace.path)
      return
    }
    void action(async () => {
      const allowed = await runWorkspaceLeaveGuards(confirmLeave)
      if (!allowed) return
      const freshList = await load(true)
      await client.manageWorkspace(workspace.workspace_id, 'open', {
        command_id: commandId('workspace_open'),
        expected_revision: freshList.revision,
      })
      await commitSelect(workspace.workspace_id)
    })
  }

  const reconcileRegisterOutcome = async (
    attemptedTargetPath: string,
    wasCreate: boolean,
    pendingWsOp: PendingWorkspaceOperation | null,
    isDeterministicDrift = false,
  ) => {
    let receiptMissing = false
    if (pendingWsOp && typeof client.workspaceCommandReceipt === 'function') {
      if (await reconcilePendingWorkspaceOp(pendingWsOp)) return
      receiptMissing = true
    }
    const updated = await load(true).catch(() => null)
      const matchedEntry = updated?.items.find(w => w.path === attemptedTargetPath)
      if (matchedEntry) {
        if (pendingWsOp && !receiptMissing) activePendingOps.clearWorkspaceOp(pendingWsOp)
        setTarget(matchedEntry)
        setNotice(receiptMissing ? `「${matchedEntry.display_name}」已登记（回执待确认）。` : `已登记项目「${matchedEntry.display_name}」。`)
        return
      }
      if (isDeterministicDrift && pendingWsOp) activePendingOps.clearWorkspaceOp(pendingWsOp)
      if (wasCreate && attemptedTargetPath && typeof client.directories === 'function') {
        try {
          await client.directories(attemptedTargetPath)
          setCreatedFolderFallback(attemptedTargetPath)
          setNotice('目录已创建但未登记，可直接打开。')
          return
        } catch { /* directory missing */ }
      }
      setNotice('待确认，请刷新工作区列表。')
  }

  const submitRegister = () => {
    void action(async () => {
      const allowed = await runWorkspaceLeaveGuards(confirmLeave)
      if (!allowed) return
      const freshList = await load(true)
      const ownerId = freshList.receipt_owner_id
      let activePreview = preview
      if (typeof client.resolveWorkspace === 'function') {
        activePreview = await requestResolve({
          action: mode,
          path: trimmedPath,
          ...(mode === 'create' ? { name: trimmedName } : {}),
        })
        if (activePreview) setPreview(activePreview)
        if (activePreview?.outcome === 'invalid_path') {
          throw new Error('所选目录路径不可用，请检查后重试。')
        }
      }
      const cmdId = commandId('workspace_register')
      const body: Parameters<ApiClient['registerWorkspace']>[0] = {
        command_id: cmdId,
        action: mode,
        path: trimmedPath,
        ...(mode === 'create' ? { name: trimmedName } : {}),
      }
      if (
        activePreview &&
        activePreview.directory_token &&
        activePreview.resolved_root &&
        activePreview.outcome !== 'invalid_path'
      ) {
        body.expected_revision = activePreview.revision
        body.expected_root = activePreview.resolved_root
        body.expected_outcome = activePreview.outcome
        body.expected_directory_token = activePreview.directory_token
        if (
          activePreview.outcome !== 'create_new' &&
          activePreview.matched_workspace?.workspace_id
        ) {
          body.expected_workspace_id = activePreview.matched_workspace.workspace_id
        }
      }
      const pendingWsOp = ownerId
        ? activePendingOps.recordWorkspaceOp(
            {
              coreInstanceId,
              receiptOwnerId: ownerId,
              operation: mode === 'create' ? 'register_create' : 'register_open',
              commandId: cmdId,
              expectedRevision: freshList.revision,
            },
            body as unknown as Record<string, unknown>,
          )
        : null
      try {
        const result = await client.registerWorkspace(body)
        if (pendingWsOp) activePendingOps.clearWorkspaceOp(pendingWsOp)
        setTarget(result.workspace)
        await commitSelect(result.workspace.workspace_id)
      } catch (err) {
        const isCreateDrift = apiReason(err) === 'create_resolution_changed'
        if (isAmbiguousApiError(err) || isCreateDrift) {
          await reconcileRegisterOutcome(targetPath, mode === 'create', pendingWsOp, isCreateDrift)
        } else if (pendingWsOp) {
          activePendingOps.clearWorkspaceOp(pendingWsOp)
        }
        throw err
      }
    })
  }

  const manage = (kind: string) => {
    if (!target) return
    const managingTarget = target
    void action(async () => {
      const freshList = await load(true)
      const ownerId = freshList.receipt_owner_id
      let activeRelink = relinkPreview
      if (kind === 'relink' && typeof client.resolveWorkspace === 'function') {
        activeRelink = await requestResolve({
          action: 'relink',
          path: trimmedPath,
          workspace_id: managingTarget.workspace_id,
        })
        if (activeRelink) setRelinkPreview(activeRelink)
        if (activeRelink?.outcome === 'blocked_owned_by_other') {
          throw new Error(
            `目标路径已属于「${activeRelink.owner_workspace?.display_name ?? activeRelink.owner_workspace?.workspace_id}」，无法改绑。`,
          )
        }
        if (activeRelink?.outcome === 'invalid_path' || activeRelink?.outcome === 'missing_target') {
          throw new Error('目标路径或工作区不可用，请重新检查后重试。')
        }
      }
      const cmdId = commandId('workspace_' + kind)
      const payload: Parameters<ApiClient['manageWorkspace']>[2] = {
        command_id: cmdId,
        expected_revision: freshList.revision,
        ...(kind === 'rename' ? { display_name: displayName } : {}),
        ...(kind === 'relink' ? { path: trimmedPath } : {}),
      }
      if (
        kind === 'relink' &&
        activeRelink &&
        activeRelink.directory_token &&
        activeRelink.resolved_root
      ) {
        payload.expected_old_path = managingTarget.path
        payload.expected_root = activeRelink.resolved_root
        payload.expected_directory_token = activeRelink.directory_token
      }
      const pendingWsOp =
        ownerId && (kind === 'relink' || kind === 'remove')
          ? activePendingOps.recordWorkspaceOp(
              {
                coreInstanceId,
                receiptOwnerId: ownerId,
                operation: kind,
                commandId: cmdId,
                workspaceId: managingTarget.workspace_id,
                expectedRevision: freshList.revision,
              },
              payload as Record<string, unknown>,
            )
          : null

      const applyManageSuccess = async (result: Awaited<ReturnType<ApiClient['manageWorkspace']>>) => {
        if (pendingWsOp) activePendingOps.clearWorkspaceOp(pendingWsOp)
        if (kind === 'remove') {
          applyRemovedWorkspace(await load(true), managingTarget.workspace_id)
        } else {
          setTarget({ ...managingTarget, ...result.workspace })
          await load(true)
          onChange?.()
        }
      }

      if (kind === 'rename' || !subscriptionCoordinator) {
        try {
          await applyManageSuccess(await client.manageWorkspace(managingTarget.workspace_id, kind, payload))
          return
        } catch (err) {
          const isAmbiguous =
            !(err instanceof ApiError && err.details?.reasons) && isAmbiguousApiError(err)
          if (!isAmbiguous) {
            if (pendingWsOp) activePendingOps.clearWorkspaceOp(pendingWsOp)
            throw err
          }
          if (pendingWsOp && typeof client.workspaceCommandReceipt === 'function') {
            if (await reconcilePendingWorkspaceOp(pendingWsOp)) return
          }
          throw err
        }
      }

      let removedUpdate: WorkspaceList | null = null
      let reboundTarget: WorkspaceEntry | null = null
      const coordResult = await subscriptionCoordinator.withReleasedSubscriptions({
        targetWorkspaceId: managingTarget.workspace_id,
        activeWorkspaceId: selected,
        instanceId: activeCoreInstanceId,
        runLeaveGuards: () => runWorkspaceLeaveGuards(confirmLeave),
        submit: () => client.manageWorkspace(managingTarget.workspace_id, kind, payload),
        reconcile: async () => {
          try {
            let updated: WorkspaceList
            if (pendingWsOp && typeof client.workspaceCommandReceipt === 'function') {
              const rec = await activePendingOps.reconcileWorkspaceOp(client, pendingWsOp, coreInstanceId)
              updated = rec.status === 'mismatched' ? await client.workspaces() : rec.workspaces
            } else {
              updated = await client.workspaces()
            }
            const current = updated.items.find(w => w.workspace_id === managingTarget.workspace_id)
            if (!current && kind === 'remove') { removedUpdate = updated; return { kind: 'removed' } }
            if (
              current &&
              (current.path !== managingTarget.path ||
                (current.binding_epoch !== undefined &&
                  managingTarget.binding_epoch !== undefined &&
                  current.binding_epoch !== managingTarget.binding_epoch))
            ) {
              reboundTarget = current
              return { kind: 'rebound' }
            }
            return { kind: 'unchanged' }
          } catch {
            return { kind: 'failed', error: new Error('核对状态失败，请检查连接后重试。') }
          }
        },
        shouldResumeOnSuccess: () => kind !== 'remove' && kind !== 'relink',
      })

      const clearPending = () => {
        if (pendingWsOp) activePendingOps.clearWorkspaceOp(pendingWsOp)
      }
      if (coordResult.status === 'cancelled') { clearPending(); return }
      if (coordResult.status === 'succeeded') { await applyManageSuccess(coordResult.value); return }
      if (coordResult.status === 'subscription_busy') { clearPending(); throw new Error(coordResult.message) }
      if (coordResult.status === 'aborted_timeout' || coordResult.status === 'reconciled') {
        const out = coordResult.outcome
        if (out.kind === 'removed' && removedUpdate) {
          clearPending()
          applyRemovedWorkspace(removedUpdate, managingTarget.workspace_id)
          return
        }
        if (out.kind === 'rebound' && reboundTarget) {
          clearPending()
          setTarget(reboundTarget)
          await load(true)
          onChange?.()
          return
        }
        if (out.kind === 'failed') {
          if (coordResult.retryReconcile) {
            const retryFn = coordResult.retryReconcile
            setReconcileRetry(() => async () => { await retryFn() })
          }
          throw out.error instanceof Error ? out.error : new Error('操作已中止，请核对后重试。')
        }
        if (out.kind === 'unchanged') {
          clearPending()
          if (coordResult.status === 'reconciled') throw coordResult.error
          throw new Error('关闭订阅连接超时，已恢复当前连接，请重试。')
        }
      }
    })
  }

  const targetPath = mode === 'create'
    ? (trimmedPath && trimmedName ? joinFolderPath(trimmedPath, trimmedName) : '')
    : trimmedPath
  const hasRecentProjects = list.items.length > 0
  const relinkBlockedByOther = relinkPreview?.outcome === 'blocked_owned_by_other'

  const recentSection = (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2>最近项目</h2>
        <button
          type="button"
          className="editor-button"
          disabled={busy}
          onClick={() => void load(true).catch(e => setError((e as Error).message))}
        >
          刷新
        </button>
      </div>
      {list.items.length === 0 && (
        <p className="text-sm text-secondary">
          暂无最近项目。
        </p>
      )}
      {list.items.map(w => (
        <div key={w.workspace_id} className="boot-workspace-row">
          <div className="boot-workspace-meta">
            <strong title={w.display_name}>{w.display_name}</strong>
            <span title={w.path}>{w.path}</span>
            <span className={w.available ? undefined : 'text-failed'}>
              {w.available ? '可用' : '目录失效'}
            </span>
          </div>
          <div className="flex flex-wrap gap-2">
            {w.available && (
              <button
                type="button"
                className="editor-button approval-primary-action"
                disabled={busy}
                onClick={() => openRecent(w)}
              >
                打开
              </button>
            )}
            <button
              type="button"
              className="editor-button"
              disabled={busy}
              onClick={() => {
                setTarget(w)
                setDisplayName(w.display_name)
                setPath(w.path)
              }}
            >
              {w.available ? '管理' : '重连或管理'}
            </button>
          </div>
        </div>
      ))}
    </div>
  )

  const directorySection = (
    <div className="space-y-3">
      <fieldset className="space-y-2">
        <legend>打开方式</legend>
        <div className="flex flex-wrap gap-4 text-sm">
          <label className="flex items-center gap-1.5">
            <input
              type="radio"
              name="folder-mode"
              checked={mode === 'open'}
              onChange={() => setMode('open')}
            />
            打开已有文件夹
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="radio"
              name="folder-mode"
              checked={mode === 'create'}
              onChange={() => setMode('create')}
            />
            新建项目文件夹
          </label>
        </div>
      </fieldset>
      <label className="block">
        {mode === 'create' ? '父目录路径' : '目录路径'}
        <input
          ref={pathInputRef}
          aria-label="目录路径"
          className="workspace-input"
          placeholder="如 /path/to/project"
          value={path}
          onChange={e => setPath(e.target.value)}
        />
      </label>
      <div className="flex flex-wrap gap-2">
        <button type="button" className="editor-button" disabled={busy} onClick={() => browse()}>
          浏览可访问位置
        </button>
        <button type="button" className="editor-button" disabled={busy || !trimmedPath} onClick={() => browse(trimmedPath)}>
          浏览此目录
        </button>
      </div>
      {browseFeedback && (
        <p role="status" className="selection-risk-note">
          {browseFeedback}
        </p>
      )}
      {directory.roots && directory.roots.length > 0 && (
        <div className="space-y-1">
          <span className="settings-summary-label">可浏览起始目录</span>
          {directory.roots.map(root => (
            <button type="button" className="workspace-entry" key={root} onClick={() => browse(root)}>
              {root}
            </button>
          ))}
        </div>
      )}
      {directory.parent && (
        <button type="button" className="editor-button" onClick={() => browse(directory.parent!)}>
          返回上一级
        </button>
      )}
      {directory.items && directory.items.length > 0 && (
        <div className="directory-children">
          {directory.items.map(item => (
            <button type="button" className="workspace-entry" key={item.path} onClick={() => browse(item.path)}>
              {item.name}
            </button>
          ))}
        </div>
      )}
      {directory.truncated && <p className="text-sm text-secondary">列表已达 200 项，可直接输入路径。</p>}
      {mode === 'create' && (
        <label className="block">
          新文件夹名称
          <input
            aria-label="新文件夹名称"
            className="workspace-input"
            placeholder="my-project"
            value={name}
            onChange={e => setName(e.target.value)}
          />
        </label>
      )}
      <div
        className={targetPath || mode === 'create' ? 'settings-summary-card' : 'space-y-2'}
        aria-label="确认打开路径与登记说明"
      >
        {targetPath ? (
          <>
            <div>
              <span className="settings-summary-label">待登记路径</span>
              <p className="font-mono text-xs break-all mt-1">{preview?.canonical_path ?? targetPath}</p>
            </div>
            {previewPending && <p className="text-xs text-secondary">正在解析项目根目录…</p>}
            {preview?.resolved_root && (
              <div className="space-y-1 text-xs">
                <p>
                  实际项目根：<span className="font-mono break-all">{preview.resolved_root}</span>
                  {preview.predicted && '（预计归属）'}
                </p>
                {preview.scope_widened && (
                  <p className="text-failed">提示：实际工作目录扩大至项目根 {preview.resolved_root}。</p>
                )}
                {preview.outcome === 'reuse_existing' && preview.matched_workspace && (
                  <p>将打开「{preview.matched_workspace.display_name}」（{preview.matched_workspace.path}）。</p>
                )}
                {preview.outcome === 'revive_removed' && preview.matched_workspace && (
                  <p>将恢复「{preview.matched_workspace.display_name}」并保留历史。</p>
                )}
                {preview.outcome === 'already_exists' && <p>目录已存在，按打开处理。</p>}
                {preview.outcome === 'invalid_path' && <p className="text-failed">路径无效或不可打开。</p>}
                {preview.stale_similar_workspaces.length > 0 && (
                  <div className="space-y-1 border-t border-subtle pt-1">
                    <p>发现同名失效项目（不会自动合并）：</p>
                    {preview.stale_similar_workspaces.map(s => (
                      <div key={s.workspace_id} className="flex flex-wrap items-center gap-2">
                        <span className="font-mono">
                          {s.display_name}（原路径：{s.path}）
                        </span>
                        <button
                          type="button"
                          className="editor-button"
                          onClick={() => {
                            const existing = list.items.find(w => w.workspace_id === s.workspace_id)
                            setTarget(
                              existing ?? {
                                workspace_id: s.workspace_id,
                                display_name: s.display_name,
                                path: s.path,
                                available: false,
                                last_used_at: null,
                                git_root: null,
                              },
                            )
                            setDisplayName(s.display_name)
                          }}
                        >
                          选择重连
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
            <p className="settings-summary-meta">
              {mode === 'create'
                ? '将在本地创建该目录，打开后会加入最近项目。'
                : '打开后会加入最近项目。'}
            </p>
          </>
        ) : mode === 'create' ? (
          <p className="settings-summary-meta">
            将在本地创建新目录。
          </p>
        ) : null}
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="editor-button approval-primary-action"
            disabled={
              busy ||
              !trimmedPath ||
              (mode === 'create' && !trimmedName) ||
              preview?.outcome === 'invalid_path'
            }
            onClick={submitRegister}
          >
            {mode === 'create' ? '确认创建并打开' : '确认打开项目'}
          </button>
          {createdFolderFallback && (
            <button
              type="button"
              className="editor-button"
              disabled={busy}
              onClick={() => {
                setMode('open')
                setPath(createdFolderFallback)
                setName('')
                setCreatedFolderFallback(null)
              }}
            >
              打开已有目录
            </button>
          )}
          <button type="button" className="editor-button" onClick={onClose}>
            取消
          </button>
        </div>
      </div>
      {target && (
        <fieldset className="space-y-3 border-t border-subtle pt-4">
          <legend>管理项目：{target.display_name}</legend>
          <div className="text-xs space-y-1">
            <p>
              原路径：<span className="font-mono break-all">{target.path}</span>
            </p>
            {trimmedPath && (
              <>
                <p>
                  新路径：<span className="font-mono break-all">{relinkPreview?.canonical_path ?? trimmedPath}</span>
                </p>
                <p>
                  解析根：<span className="font-mono break-all">{relinkPreview?.resolved_root ?? trimmedPath}</span>
                </p>
              </>
            )}
            <p className="text-secondary">重连与移除均保留磁盘文件和原有对话历史。</p>
            {relinkBlockedByOther && relinkPreview?.owner_workspace && (
              <p className="text-failed">
                目标路径已属于「{relinkPreview.owner_workspace.display_name}」（
                {relinkPreview.owner_workspace.workspace_id}），禁止改绑。
              </p>
            )}
          </div>
          <label className="block">
            项目名称
            <input
              aria-label="工作区名称"
              className="workspace-input"
              value={displayName}
              onChange={e => setDisplayName(e.target.value)}
            />
          </label>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className="editor-button"
              disabled={busy || !displayName}
              onClick={() => manage('rename')}
            >
              保存名称
            </button>
            <button
              type="button"
              className="editor-button"
              disabled={busy || !trimmedPath || relinkBlockedByOther}
              onClick={() => manage('relink')}
            >
              重连到上述路径
            </button>
            <button type="button" className="editor-button" disabled={busy} onClick={() => manage('remove')}>
              从列表移除
            </button>
          </div>
          <button
            type="button"
            className="editor-button"
            disabled={busy || !!target.git_root}
            onClick={() => manage('git-init')}
          >
            在此项目初始化 Git
          </button>
        </fieldset>
      )}
    </div>
  )

  return createPortal(
    <dialog
      ref={dialog}
      className="workspace-dialog"
      aria-label="打开项目文件夹"
      onCancel={event => {
        event.preventDefault()
        onClose()
      }}
    >
      <section className="workspace-management-panel">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h1 className="font-serif text-2xl">打开项目文件夹</h1>
          <button type="button" className="editor-button" onClick={onClose}>
            关闭
          </button>
        </div>
        {error && <p role="alert" className="text-failed">{error}</p>}
        {notice && (
          <div role="status" className="text-sm space-y-2">
            <p>{notice}</p>
            {reconcileRetry && (
              <button type="button" className="editor-button" disabled={busy} onClick={() => void reconcileRetry()}>
                重新核对状态
              </button>
            )}
          </div>
        )}
        {pendingSnap.workspaceOps.length > 0 && (
          <div className="selection-binding-card space-y-2 mb-3" role="region" aria-label="待核对的工作区管理操作">
            <div className="text-sm font-medium">存在未确认的工作区管理操作</div>
            {pendingSnap.storageRiskNotice && (
              <p className="text-xs text-secondary">{pendingSnap.storageRiskNotice}</p>
            )}
            {pendingSnap.workspaceOps.map(op => {
              const hasRam = Boolean(activePendingOps.getTransientWorkspacePayload(op))
              const sameInst = op.coreInstanceId === coreInstanceId
              const canVerify = op.operation === 'remove' || (Boolean(trimmedPath) && (op.operation !== 'register_create' || Boolean(trimmedName)))
              return (
                <div key={`${op.coreInstanceId}:${op.receiptOwnerId}:${op.operation}:${op.commandId}`} className="text-xs space-y-1.5 border-t border-subtle pt-2">
                  <div>操作：{WORKSPACE_OP_LABELS[op.operation]}{op.workspaceId ? `（${op.workspaceId}）` : ''}</div>
                  <div className="text-secondary">{!sameInst ? 'Core 已变，请刷新列表核对。' : hasRam ? '可核对回执。' : '请刷新列表或重输路径核对回执。'}</div>
                  <div className="flex flex-wrap gap-2">
                    <button type="button" className="editor-button" disabled={busy} onClick={() => void load(true).catch(e => setError(formatWorkspaceActionError(e, '加载工作区列表失败')))}>加载工作区列表</button>
                    {sameInst && (hasRam || canVerify) && <button type="button" className="editor-button approval-primary-action" disabled={busy} onClick={() => void reconcilePendingWorkspaceOp(op, hasRam ? undefined : manualWsPayload(op, trimmedPath, trimmedName))}>核对管理回执</button>}
                    <button type="button" className="editor-button" disabled={busy} onClick={() => activePendingOps.clearWorkspaceOp(op)}>清除待核对记录</button>
                  </div>
                </div>
              )
            })}
          </div>
        )}
        <div className="workspace-management-grid">
          {hasRecentProjects ? (
            <>
              {recentSection}
              {directorySection}
            </>
          ) : (
            <>
              {directorySection}
              {recentSection}
            </>
          )}
        </div>
      </section>
    </dialog>,
    document.body,
  )
}
