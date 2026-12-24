import { useEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { formatApiError, type ApiClient } from '../api/client'
import type { SessionActionsResponse, SessionMetadata, SessionWire } from '../api/types'
import type { PendingBusinessOperation, PendingOperationsStore } from '../state/pendingOperations'
import {
  TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE,
  createLifecycleConfirmSnapshot,
  describeSessionActions,
  executeSessionLifecycle,
  retryPendingArchive,
  updateSessionMetadataSafely,
  type LifecycleConfirmSnapshot,
  type LifecycleExecutionResult,
  type LifecycleGuidance,
} from '../state/sessionLifecycle'
import type { SidebarStore } from '../state/sidebar'

const GUIDANCE_LABELS: Partial<Record<LifecycleGuidance, string>> = {
  view_run: '查看运行状态',
  handle_queue: '处理排队输入',
  view_workflow: '查看工作流',
  recover_session: '前往恢复流程',
}

export function useSessionActionsQuery(
  client: ApiClient,
  workspaceId: string,
  session: SessionWire,
) {
  const [actionsRes, setActionsRes] = useState<SessionActionsResponse | null>(null)
  const [loadingActions, setLoadingActions] = useState(false)
  const [actionsError, setActionsError] = useState<string | null>(null)
  const seqRef = useRef(0)

  const loadActions = async (): Promise<SessionActionsResponse | null> => {
    const seq = ++seqRef.current
    setLoadingActions(true)
    setActionsError(null)
    try {
      const next = await client.sessionActions(workspaceId, session.session_id)
      if (seqRef.current === seq) setActionsRes(next)
      return next
    } catch (err) {
      if (seqRef.current === seq) setActionsError(formatApiError(err, '无法读取会话操作条件'))
      return null
    } finally {
      if (seqRef.current === seq) setLoadingActions(false)
    }
  }

  return {
    actionsRes,
    setActionsRes,
    loadingActions,
    actionsError,
    loadActions,
    cancelActions: () => {
      seqRef.current += 1
    },
  }
}

export async function runMetadataMutation(opts: {
  client: ApiClient
  workspaceId: string
  session: SessionWire
  actionsRes: SessionActionsResponse | null
  patch: { title?: string; pinned?: boolean }
  onActionsUpdated: (next: SessionActionsResponse) => void
  onUpdated: (metadata: SessionMetadata) => Promise<void> | void
  onError: (msg: string) => void
}) {
  const res = await updateSessionMetadataSafely({
    client: opts.client,
    workspaceId: opts.workspaceId,
    sessionId: opts.session.session_id,
    expectedRevision: Math.max(opts.session.metadata?.revision ?? 0, opts.actionsRes?.metadata.revision ?? 0),
    ...opts.patch,
  })
  if (res.status === 'updated') {
    await opts.onUpdated(res.metadata)
    return true
  }
  if (res.status === 'stale_conflict' && res.latestActions) opts.onActionsUpdated(res.latestActions)
  opts.onError(res.message)
  return false
}

function NoticeBox({
  label,
  message,
  detail,
  risk,
  children,
}: {
  label: string
  message: string
  detail?: string | null
  risk?: string | null
  children: ReactNode
}) {
  return (
    <div className="selection-error-box space-y-1.5" role="region" aria-label={label}>
      <div className="text-xs">{message}</div>
      {detail && <div className="text-xs text-secondary">{detail}</div>}
      {risk && <div className="text-xs text-secondary">{risk}</div>}
      <div className="flex flex-wrap gap-2 pt-1">{children}</div>
    </div>
  )
}

export interface SessionLifecycleControlsProps {
  client: ApiClient
  workspaceId: string
  session: SessionWire
  endRecordId?: string | null
  pendingOperations: PendingOperationsStore
  coreInstanceId: string
  actionsRes: SessionActionsResponse | null
  loadingActions: boolean
  actionsError: string | null
  onReloadActions: () => Promise<SessionActionsResponse | null> | void
  onActionsUpdated?: (next: SessionActionsResponse) => void
  onLifecycleSuccess: (result: { action: 'archive' | 'unarchive'; session: SessionWire }) => Promise<void> | void
  onError?: (msg: string | null) => void
  onBusyChange?: (busy: boolean) => void
  onOpenGuidance?: (guidance: LifecycleGuidance) => void
  disabled?: boolean
  confirmOpen: boolean
  onConfirmOpenChange: (open: boolean) => void
}

export function SessionLifecycleControls({
  client,
  workspaceId,
  session,
  endRecordId,
  pendingOperations,
  coreInstanceId,
  actionsRes,
  loadingActions,
  actionsError,
  onReloadActions,
  onActionsUpdated,
  onLifecycleSuccess,
  onError,
  onBusyChange,
  onOpenGuidance,
  disabled = false,
  confirmOpen,
  onConfirmOpenChange,
}: SessionLifecycleControlsProps) {
  const pendingSnap = useSyncExternalStore(
    pendingOperations.subscribe,
    pendingOperations.getSnapshot,
    pendingOperations.getSnapshot,
  )
  const [confirmSnapshot, setConfirmSnapshot] = useState<LifecycleConfirmSnapshot | null>(null)
  const [reconfirmMessage, setReconfirmMessage] = useState<string | null>(null)
  const [lostState, setLostState] = useState<{
    action: 'archive' | 'unarchive'
    snapshot: LifecycleConfirmSnapshot
    message: string
    op?: PendingBusinessOperation
  } | null>(null)
  const [submitting, setSubmitting] = useState(false)

  const pendingArchiveOp = pendingSnap.businessOps.find(
    op =>
      op.coreInstanceId === coreInstanceId &&
      op.workspaceId === workspaceId &&
      op.parentSessionId === session.session_id &&
      op.opKind === 'archive' &&
      op.phase === 'task_cancelled_archive_pending',
  )
  const effectiveActions = actionsRes
  const presentation = effectiveActions ? describeSessionActions(effectiveActions) : null
  const isBusy = disabled || submitting
  const risk = pendingSnap.storageRiskNotice

  const runBusy = (fn: () => Promise<void>) => {
    if (isBusy) return
    setSubmitting(true)
    onBusyChange?.(true)
    onError?.(null)
    void fn().finally(() => {
      setSubmitting(false)
      onBusyChange?.(false)
    })
  }

  const handleResult = async (
    actionKind: 'archive' | 'unarchive',
    snapshot: LifecycleConfirmSnapshot | null,
    res: LifecycleExecutionResult,
  ) => {
    if (res.status === 'archived' || res.status === 'unarchived') {
      onConfirmOpenChange(false)
      setConfirmSnapshot(null)
      setReconfirmMessage(null)
      setLostState(null)
      await onLifecycleSuccess({ action: actionKind, session: res.session })
      return
    }
    if ('latestActions' in res && res.latestActions) onActionsUpdated?.(res.latestActions)
    onConfirmOpenChange(false)
    setConfirmSnapshot(null)
    setReconfirmMessage(null)
    setLostState(null)
    if (res.status === 'task_cancelled_archive_pending') onError?.(null)
    else if (res.status === 'needs_reconfirm' || res.status === 'stale_conflict') setReconfirmMessage(res.message)
    else if (res.status === 'response_lost' && snapshot) {
      setLostState({ action: actionKind, snapshot, message: res.message, op: res.pendingOp })
    } else if (res.status === 'failed') onError?.(res.message)
  }

  const runLifecycle = (actionKind: 'archive' | 'unarchive', snapshot: LifecycleConfirmSnapshot, cancelFirst: boolean) =>
    runBusy(async () =>
      handleResult(
        actionKind,
        snapshot,
        await executeSessionLifecycle({
          client,
          snapshot,
          action: actionKind,
          requireCancelFirst: cancelFirst,
          pending: { store: pendingOperations, coreInstanceId },
        }),
      ),
    )

  const handleRecheck = () =>
    runBusy(async () => {
      setReconfirmMessage(null)
      setLostState(null)
      setConfirmSnapshot(null)
      onConfirmOpenChange(false)
      await onReloadActions()
    })

  if (pendingArchiveOp) {
    return (
      <NoticeBox label="继续归档对话" message={TASK_CANCELLED_ARCHIVE_PENDING_MESSAGE} risk={risk}>
        <button
          type="button"
          className="editor-button approval-primary-action"
          disabled={isBusy}
          onClick={() => runBusy(async () => handleResult('archive', null, await retryPendingArchive(client, pendingArchiveOp, pendingOperations)))}
        >
          重试归档
        </button>
      </NoticeBox>
    )
  }

  if (reconfirmMessage) {
    const taskLabel = presentation?.archive.taskStatusLabel
    const detail = presentation
      ? `${taskLabel ? `当前任务：${taskLabel} · ` : ''}${
          effectiveActions?.session.lifecycle === 'archived' ? presentation.unarchive.summary : presentation.archive.summary
        }`
      : null
    return (
      <NoticeBox label="重新核对归档状态" message={reconfirmMessage} detail={detail}>
        <button type="button" className="editor-button" disabled={isBusy} onClick={handleRecheck}>
          重新核对状态
        </button>
      </NoticeBox>
    )
  }

  if (lostState) {
    return (
      <NoticeBox label="核对操作结果" message={lostState.message} risk={risk}>
        <button
          type="button"
          className="editor-button"
          disabled={isBusy}
          onClick={() =>
            runBusy(async () => {
              if (lostState.op && typeof client.commandReceipt === 'function') {
                const res = await pendingOperations.reconcileBusinessReceipt(client, lostState.op, coreInstanceId)
                const fresh = await onReloadActions()
                if (res.status === 'confirmed') {
                  pendingOperations.clearBusinessOp(lostState.op)
                  setLostState(null)
                  await onLifecycleSuccess({
                    action: lostState.action,
                    session: fresh?.session ?? { ...session, lifecycle: lostState.action === 'archive' ? 'archived' : 'active' },
                  })
                }
              } else {
                await onReloadActions()
              }
            })
          }
        >
          继续核对
        </button>
        <button type="button" className="editor-button approval-primary-action" disabled={isBusy} onClick={() => runLifecycle(lostState.action, lostState.snapshot, false)}>
          使用原命令重试
        </button>
      </NoticeBox>
    )
  }

  if (loadingActions && !effectiveActions) return <p className="text-xs text-secondary">正在核对操作条件…</p>
  if (actionsError && !effectiveActions) {
    return (
      <div className="space-y-1.5">
        <p className="text-xs text-failed">{actionsError}</p>
        <button type="button" className="editor-button" disabled={isBusy} onClick={handleRecheck}>重新核对状态</button>
      </div>
    )
  }
  if (!effectiveActions || !presentation) {
    return (
      <button type="button" className="editor-button" disabled={isBusy || (session.lifecycle === 'archived' && session.health !== 'ok')}>
        {session.lifecycle === 'archived' ? '恢复对话' : session.current_task_run_id ? '结束当前任务并归档' : '归档对话'}
      </button>
    )
  }

  const archived = effectiveActions.session.lifecycle === 'archived'
  const p = archived ? presentation.unarchive : presentation.archive
  const isCancelFirst = !archived && p.mode === 'cancel_task_first'

  if (!archived && confirmOpen && confirmSnapshot) {
    return (
      <NoticeBox
        label="确认归档对话"
        message={`原对话：${session.metadata?.title || '新对话'} · ${
          isCancelFirst ? p.summary : '当前无运行中任务，仅归档此对话。'
        }`}
        detail="归档不会删除项目文件。"
      >
        <button type="button" className="editor-button" disabled={isBusy} onClick={() => runLifecycle('archive', confirmSnapshot, isCancelFirst)}>
          {isCancelFirst ? '确认停止任务并归档' : '确认归档对话'}
        </button>
        <button type="button" className="editor-button" disabled={isBusy} onClick={() => { onConfirmOpenChange(false); setConfirmSnapshot(null) }}>
          取消
        </button>
      </NoticeBox>
    )
  }

  const gLabel = onOpenGuidance ? GUIDANCE_LABELS[p.guidance] : undefined
  return (
    <div className="space-y-1.5">
      {!archived && p.taskStatusLabel && <p className="text-xs text-secondary">当前任务状态：{p.taskStatusLabel}</p>}
      {p.healthWarning && <p className="text-xs text-failed">{p.healthWarning}</p>}
      {!p.allowed && !p.healthWarning && <p className="text-xs text-secondary">{p.summary}</p>}
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className="editor-button"
          disabled={isBusy || !p.allowed || (archived && effectiveActions.session.health !== 'ok')}
          onClick={() => {
            const snap = createLifecycleConfirmSnapshot({ workspaceId, actions: effectiveActions, endRecordId })
            if (archived) runLifecycle('unarchive', snap, false)
            else {
              setConfirmSnapshot(snap)
              onConfirmOpenChange(true)
            }
          }}
        >
          {archived ? '恢复对话' : isCancelFirst ? '结束当前任务并归档' : '归档对话'}
        </button>
        {!p.allowed && gLabel && onOpenGuidance && (
          <button type="button" className="editor-button" disabled={isBusy} onClick={() => onOpenGuidance(p.guidance)}>{gLabel}</button>
        )}
      </div>
    </div>
  )
}

export function SessionRowMenuBody({
  workspaceId,
  session,
  store,
  pendingOperations,
  coreInstanceId,
  onClose,
  onOpen,
}: {
  workspaceId: string
  session: SessionWire
  store: SidebarStore
  pendingOperations: PendingOperationsStore
  coreInstanceId: string
  onClose: () => void
  onOpen: () => void
}) {
  const [title, setTitle] = useState(session.metadata?.title ?? '')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [confirmOpen, setConfirmOpen] = useState(false)
  const { actionsRes, setActionsRes, loadingActions, actionsError, loadActions, cancelActions } =
    useSessionActionsQuery(store.client, workspaceId, session)

  useEffect(() => {
    void loadActions()
    return cancelActions
  }, [workspaceId, session.session_id])

  const saveMetadata = async (patch: { title?: string; pinned?: boolean }) => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await runMetadataMutation({
        client: store.client,
        workspaceId,
        session,
        actionsRes,
        patch,
        onActionsUpdated: next => {
          setActionsRes(next)
          void store.applyMetadataUpdate(workspaceId, session, next.metadata)
        },
        onUpdated: metadata => {
          void store.applyMetadataUpdate(workspaceId, session, metadata)
          onClose()
        },
        onError: setError,
      })
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const currentPinned = actionsRes?.metadata.pinned ?? session.metadata?.pinned ?? false

  return (
    <>
      {error !== null && <p role="alert" className="menu-error">{error}</p>}
      <label className="menu-field">对话名称
        <input
          aria-label="对话名称"
          className="workspace-input"
          maxLength={120}
          value={title}
          onChange={event => setTitle(event.target.value)}
          onKeyDown={event => {
            if (event.key === 'Enter' && title.trim() && !busy) void saveMetadata({ title: title.trim() })
          }}
        />
      </label>
      <button type="button" disabled={busy || !title.trim() || title.trim() === (session.metadata?.title ?? '')} onClick={() => void saveMetadata({ title: title.trim() })}>
        保存名称
      </button>
      <button type="button" disabled={busy} onClick={() => void saveMetadata({ pinned: !currentPinned })}>
        {currentPinned ? '取消置顶' : '置顶'}
      </button>
      <SessionLifecycleControls
        client={store.client}
        workspaceId={workspaceId}
        session={session}
        pendingOperations={pendingOperations}
        coreInstanceId={coreInstanceId}
        actionsRes={actionsRes}
        loadingActions={loadingActions}
        actionsError={actionsError}
        onReloadActions={loadActions}
        onActionsUpdated={setActionsRes}
        onLifecycleSuccess={result => {
          store.applyLifecycleSession(workspaceId, result.session, result.action === 'archive', session)
          onClose()
        }}
        onError={setError}
        onBusyChange={setBusy}
        onOpenGuidance={() => { onClose(); onOpen() }}
        disabled={busy}
        confirmOpen={confirmOpen}
        onConfirmOpenChange={setConfirmOpen}
      />
    </>
  )
}
