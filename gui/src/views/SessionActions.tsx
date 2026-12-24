import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { formatApiError, isAmbiguousApiError, type ApiClient } from '../api/client'
import type {
  BoundaryPreview,
  CheckpointPreviewWire,
  CheckpointsPreviewResponse,
  SessionWire,
} from '../api/types'
import {
  PendingOperationsStore,
  type PendingBusinessOperation,
} from '../state/pendingOperations'
import {
  SESSION_HEALTH_LABELS,
  SESSION_LIFECYCLE_LABELS,
  isStaleConflictError,
  type LifecycleGuidance,
} from '../state/sessionLifecycle'
import { commandId } from './lib/editor'
import { formatTimestamp } from './lib/labels'
import { CopyButton } from './lib/markdownParts'
import { useDismissablePopover } from './lib/popover'
import {
  SessionLifecycleControls,
  runMetadataMutation,
  useSessionActionsQuery,
} from './SessionLifecycleControls'

function isCheckpointValid(checkpoint: CheckpointPreviewWire): boolean {
  return checkpoint.valid === true && checkpoint.turn_number != null
}

function formatBoundaryParts(turn: number | null | undefined, summary?: string | null, boundaryAt?: string | null): string {
  const t = turn != null ? `第 ${turn} 轮之后` : ''
  const s = summary ? `${t ? ' · ' : ''}${summary}` : ''
  const tm = boundaryAt ? ` · ${formatTimestamp(boundaryAt)}` : ''
  return `${t}${s}${tm}`
}

function formatCheckpointLabel(checkpoint: CheckpointPreviewWire): string {
  if (!isCheckpointValid(checkpoint)) {
    const reason = checkpoint.invalid_reason ? `（${checkpoint.invalid_reason}）` : ''
    const head = checkpoint.turn_number != null ? `${formatBoundaryParts(checkpoint.turn_number, checkpoint.summary)} · ` : ''
    return `${head}边界不可验证，无法分叉${reason}`
  }
  return formatBoundaryParts(checkpoint.turn_number, checkpoint.summary, checkpoint.boundary_at)
}

function formatCurrentEndLabel(end: BoundaryPreview | null | undefined): string {
  if (!end) return '当前对话末尾'
  const parts = formatBoundaryParts(end.turn_number, end.summary, end.boundary_at)
  return end.turn_number != null || end.summary ? `当前末尾（${parts}）` : `当前末尾${parts}`
}

function isStaleForkError(error: unknown): boolean {
  return (
    isStaleConflictError(error) ||
    (Boolean(error) &&
      typeof error === 'object' &&
      (error as { details?: { reason?: unknown } }).details?.reason === 'history_changed')
  )
}

function optionsFromForkOp(op: PendingBusinessOperation): {
  checkpoint_id?: string
  expected_end_record_id?: string
} {
  if (op.checkpointId) return { checkpoint_id: op.checkpointId }
  if (op.expectedEndRecordId) return { expected_end_record_id: op.expectedEndRecordId }
  return {}
}

type ForkRecoveryState =
  | { kind: 'confirmed'; op: PendingBusinessOperation; resultSessionId: string | null }
  | { kind: 'unconfirmed_same_instance'; op: PendingBusinessOperation }
  | {
      kind: 'instance_changed'
      op: PendingBusinessOperation
      wsAvailable: boolean | null
      parentAvailable: boolean | null
    }
  | { kind: 'mismatch'; op: PendingBusinessOperation }

export function SessionActions({
  client,
  workspace,
  session,
  active,
  pendingOperations,
  activeCoreInstanceId = null,
  onChanged,
  onFork,
  onNew,
  onInspectRecovery,
  onOpenWorkflow,
}: {
  client: ApiClient
  workspace: string
  session: SessionWire
  active: boolean
  pendingOperations?: PendingOperationsStore
  activeCoreInstanceId?: string | null
  onChanged: () => Promise<void>
  onFork: (session: SessionWire) => void
  onNew?: () => Promise<void>
  onInspectRecovery?: () => void
  onOpenWorkflow?: () => void
}) {
  const [fallbackPendingOps] = useState(() => pendingOperations ?? new PendingOperationsStore())
  const activePendingOps = pendingOperations ?? fallbackPendingOps
  const pendingSnap = useSyncExternalStore(
    activePendingOps.subscribe,
    activePendingOps.getSnapshot,
    activePendingOps.getSnapshot,
  )
  const coreInstanceId = activeCoreInstanceId ?? 'unknown'

  const prevTargetRef = useRef<{ coreId: string; workspace: string } | null>(null)
  useEffect(() => {
    const prev = prevTargetRef.current
    prevTargetRef.current = { coreId: coreInstanceId, workspace }
    if (prev && (prev.coreId !== coreInstanceId || prev.workspace !== workspace)) {
      activePendingOps.supersedeOtherTargets({
        coreInstanceId,
        keepWorkspaceId: workspace,
      })
    }
  }, [activePendingOps, coreInstanceId, workspace])

  const [title, setTitle] = useState(session.metadata?.title ?? '')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState<CheckpointsPreviewResponse | null>(null)
  const [loadingPreview, setLoadingPreview] = useState(false)
  const [checkpoint, setCheckpoint] = useState('')
  const [pendingAction, setPendingAction] = useState<'fork' | null>(null)
  const [confirmArchiveOpen, setConfirmArchiveOpen] = useState(false)
  const { actionsRes, setActionsRes, loadingActions, actionsError, loadActions, cancelActions } =
    useSessionActionsQuery(client, workspace, session)
  const [forkRecovery, setForkRecovery] = useState<ForkRecoveryState | null>(null)
  const previewSeq = useRef(0)
  const menu = useDismissablePopover()

  const loadPreview = async (
    preserveSelection = false,
  ): Promise<CheckpointsPreviewResponse | null> => {
    const seq = ++previewSeq.current
    setLoadingPreview(true)
    try {
      const next = await client.sessionCheckpoints(workspace, session.session_id)
      if (previewSeq.current !== seq) return null
      setPreview(next)
      const firstValid = next.checkpoints.find(isCheckpointValid)?.checkpoint_id ?? ''
      setCheckpoint(prev => {
        if (
          preserveSelection &&
          prev &&
          next.checkpoints.some(c => c.checkpoint_id === prev && isCheckpointValid(c))
        ) {
          return prev
        }
        if (next.current_end === null && firstValid) {
          return firstValid
        }
        return ''
      })
      return next
    } catch (err) {
      if (previewSeq.current === seq) {
        setPreview(null)
        setError((err as Error).message)
      }
      return null
    } finally {
      if (previewSeq.current === seq) setLoadingPreview(false)
    }
  }

  const setUnconfirmedRecovery = async (op: PendingBusinessOperation) => {
    if (op.coreInstanceId === coreInstanceId) { setForkRecovery({ kind: 'unconfirmed_same_instance', op }); return }
    let wsAvailable: boolean | null = null
    let parentAvailable: boolean | null = null
    if (typeof client.workspaces === 'function') {
      try { wsAvailable = (await client.workspaces()).items.some(i => i.workspace_id === workspace && i.available && !i.removed) } catch { wsAvailable = false }
    }
    if (wsAvailable !== false && typeof client.chatSession === 'function') {
      try { await client.chatSession(workspace, session.session_id); parentAvailable = true } catch { parentAvailable = false }
    }
    setForkRecovery({ kind: 'instance_changed', op, wsAvailable, parentAvailable })
  }

  const reconcileForkPending = async (op: PendingBusinessOperation) => {
    if (typeof client.commandReceipt !== 'function') { await setUnconfirmedRecovery(op); return }
    try {
      const res = await activePendingOps.reconcileBusinessReceipt(client, op, coreInstanceId)
      if (res.status === 'confirmed') setForkRecovery({ kind: 'confirmed', op: res.op, resultSessionId: res.resultSessionId })
      else if (res.status === 'receipt_mismatch') setForkRecovery({ kind: 'mismatch', op: res.op })
      else await setUnconfirmedRecovery(res.op)
    } catch { await setUnconfirmedRecovery(op) }
  }

  const executeForkSubmit = async (op: PendingBusinessOperation, options: { checkpoint_id?: string; expected_end_record_id?: string }) => {
    if (busy) return
    setBusy(true); setError(null)
    try {
      const result = await client.sessionFork(workspace, session.session_id, op.commandId, options)
      activePendingOps.clearBusinessOp(op); setForkRecovery(null); setPendingAction(null)
      onFork(result.session); await onChanged()
    } catch (err) {
      if (isStaleForkError(err)) {
        activePendingOps.clearBusinessOp(op); setForkRecovery(null); setPendingAction(null)
        if (await loadPreview(true)) setError('历史已变，请重新确认。')
        return
      }
      if (isAmbiguousApiError(err)) { setPendingAction(null); await reconcileForkPending(op); return }
      activePendingOps.clearBusinessOp(op); setForkRecovery(null)
      setError(formatApiError(err, '创建新对话失败'))
      await onChanged().catch(() => {})
    } finally { setBusy(false) }
  }

  const openConfirmedFork = async (op: PendingBusinessOperation, resultSessionId: string | null) => {
    if (!resultSessionId || busy) return
    setBusy(true); setError(null)
    let targetSession: SessionWire = { ...session, session_id: resultSessionId, parent_session_id: session.session_id }
    try {
      if (typeof client.chatSession === 'function') {
        try { targetSession = (await client.chatSession(workspace, resultSessionId)).session } catch { /* fallback */ }
      }
      activePendingOps.clearBusinessOp(op); setForkRecovery(null); onFork(targetSession)
    } finally { setBusy(false) }
  }

  const saveMetadata = async (patch: { title?: string; pinned?: boolean }) => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await runMetadataMutation({
        client,
        workspaceId: workspace,
        session,
        actionsRes,
        patch,
        onActionsUpdated: async next => {
          setActionsRes(next)
          await onChanged().catch(() => {})
        },
        onUpdated: () => onChanged(),
        onError: setError,
      })
    } finally {
      setBusy(false)
    }
  }

  const handleGuidance = (guidance: LifecycleGuidance) => {
    if (guidance === 'recover_session') {
      onInspectRecovery?.()
    } else if (guidance === 'view_workflow') {
      onOpenWorkflow?.()
    }
  }

  const sessionName = session.metadata?.title || '新对话'
  const updatedText = formatTimestamp(session.updated_at)
  const checkpoints = preview?.checkpoints ?? []
  const currentEnd = preview?.current_end
  const hasValidCheckpoint = checkpoints.some(isCheckpointValid)
  const forkBlocked = preview?.forkable === false
  const emptyUnforkable = forkBlocked && !currentEnd && !hasValidCheckpoint
  const selectedCheckpoint = checkpoint
    ? checkpoints.find(c => c.checkpoint_id === checkpoint && isCheckpointValid(c))
    : undefined
  const canForkSelected =
    preview !== null &&
    !loadingPreview &&
    !forkBlocked &&
    (checkpoint ? Boolean(selectedCheckpoint) : currentEnd !== null)

  const selectedForkLabel = selectedCheckpoint
    ? formatCheckpointLabel(selectedCheckpoint)
    : formatCurrentEndLabel(currentEnd)
  const selectedSummary = selectedCheckpoint ? selectedCheckpoint.summary : currentEnd?.summary
  const currentPinned = actionsRes?.metadata.pinned ?? session.metadata?.pinned ?? false
  const storageRiskNotice = pendingSnap.storageRiskNotice

  return (
    <details
      ref={menu}
      className="session-actions"
      onToggle={e => {
        if (e.currentTarget.open) {
          setTitle(session.metadata?.title ?? '')
          setPendingAction(null)
          setConfirmArchiveOpen(false)
          setError(null)
          setForkRecovery(null)
          void loadPreview(false)
          void loadActions()
          const pendingFork = activePendingOps
            .findPendingBusinessOps({
              workspaceId: workspace,
              parentSessionId: session.session_id,
              opKind: 'fork',
              includeCompleted: true,
            })
            .find(op => op.phase !== 'completed' || Boolean(op.resultSessionId))
          if (pendingFork) {
            if (pendingFork.phase === 'completed' && pendingFork.resultSessionId) {
              setForkRecovery({
                kind: 'confirmed',
                op: pendingFork,
                resultSessionId: pendingFork.resultSessionId,
              })
            } else {
              void reconcileForkPending(pendingFork)
            }
          }
        } else {
          previewSeq.current += 1
          cancelActions()
          setPendingAction(null)
          setConfirmArchiveOpen(false)
        }
      }}
    >
      <summary className="editor-button">管理对话</summary>
      <div className="session-action-popover space-y-3">
        <div className="space-y-1">
          <div className="text-xs text-secondary">当前对话</div>
          <div className="font-medium text-sm">{sessionName}</div>
          <div className="text-xs text-secondary">
            更新于 {updatedText} · {SESSION_LIFECYCLE_LABELS[session.lifecycle] ?? session.lifecycle}
            {session.health !== 'ok' ? ` · ${SESSION_HEALTH_LABELS[session.health] ?? session.health}` : ''}
          </div>
        </div>

        {error && <p role="alert" className="text-failed">{error}</p>}

        <section className="space-y-2" aria-label="名称与置顶">
          <label className="block">
            对话名称
            <input
              aria-label="对话名称"
              className="workspace-input"
              maxLength={120}
              value={title}
              onChange={e => setTitle(e.target.value)}
            />
          </label>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className="editor-button"
              disabled={busy || !title.trim()}
              onClick={() => void saveMetadata({ title: title.trim() })}
            >
              保存对话名称
            </button>
            <button
              type="button"
              className="editor-button"
              disabled={busy}
              onClick={() => void saveMetadata({ pinned: !currentPinned })}
            >
              {currentPinned ? '取消置顶' : '置顶对话'}
            </button>
          </div>
        </section>

        <section className="space-y-2 border-t border-subtle pt-3" aria-label="从这条消息开始新对话">
          {forkRecovery && (
            <div className="selection-binding-card space-y-1.5" role="region" aria-label="分叉核对">
              <div className="text-xs">
                {forkRecovery.kind === 'confirmed'
                  ? '新对话已创建。'
                  : forkRecovery.kind === 'unconfirmed_same_instance'
                    ? '响应丢失，尚未确认是否创建。'
                    : forkRecovery.kind === 'instance_changed'
                      ? 'Core 已变更，禁止重发；请检查列表。'
                      : '回执不匹配，请核对列表。'}
              </div>
              {forkRecovery.kind === 'instance_changed' && (
                <div className="text-xs text-secondary">
                  工作区：{forkRecovery.wsAvailable === false ? '不可用' : '可用'} · 原对话：
                  {forkRecovery.parentAvailable === false ? '不可用' : '可用'}
                </div>
              )}
              {(forkRecovery.kind === 'unconfirmed_same_instance' ||
                forkRecovery.kind === 'instance_changed') &&
                storageRiskNotice && (
                  <div className="text-xs text-secondary">{storageRiskNotice}</div>
                )}
              <div className="flex flex-wrap gap-2 pt-1">
                {forkRecovery.kind === 'confirmed' && (
                  <button
                    type="button"
                    className="editor-button approval-primary-action"
                    disabled={busy || !forkRecovery.resultSessionId}
                    onClick={() => void openConfirmedFork(forkRecovery.op, forkRecovery.resultSessionId)}
                  >
                    已创建，打开新对话
                  </button>
                )}
                {forkRecovery.kind === 'unconfirmed_same_instance' && (
                  <>
                    <button
                      type="button"
                      className="editor-button"
                      disabled={busy}
                      onClick={() => void reconcileForkPending(forkRecovery.op)}
                    >
                      尚未确认，继续核对
                    </button>
                    <button
                      type="button"
                      className="editor-button approval-primary-action"
                      disabled={busy}
                      onClick={() => void executeForkSubmit(forkRecovery.op, optionsFromForkOp(forkRecovery.op))}
                    >
                      使用原命令重试
                    </button>
                  </>
                )}
                {(forkRecovery.kind === 'instance_changed' || forkRecovery.kind === 'mismatch') && (
                  <button
                    type="button"
                    className="editor-button"
                    disabled={busy}
                    onClick={() => {
                      activePendingOps.clearBusinessOp(forkRecovery.op)
                      setForkRecovery(null)
                    }}
                  >
                    清除待核对记录
                  </button>
                )}
              </div>
            </div>
          )}

          {loadingPreview && preview === null ? (
            <p className="text-xs text-secondary">正在读取可分叉边界…</p>
          ) : emptyUnforkable ? (
            <div className="space-y-2">
              <p className="text-xs text-secondary">
                {preview?.blocked_reason || '当前对话暂无已完成轮次，暂不可分叉。'}
              </p>
              {onNew && (
                <button
                  type="button"
                  className="editor-button"
                  disabled={busy}
                  onClick={() => void onNew()}
                >
                  新建空白对话
                </button>
              )}
            </div>
          ) : (
            <>
              <label className="block">
                从这条消息开始新对话
                <select
                  aria-label="分叉切点"
                  className="workspace-input"
                  value={checkpoint}
                  disabled={loadingPreview || preview === null}
                  onChange={e => {
                    const nextVal = e.target.value
                    setCheckpoint(nextVal)
                    setPendingAction(null)
                    setForkRecovery(null)
                    const boundaryKey = nextVal
                      ? `cp:${nextVal}`
                      : `end:${currentEnd?.record_id ?? 'none'}`
                    activePendingOps.supersedeOtherTargets({
                      coreInstanceId,
                      workspaceId: workspace,
                      parentSessionId: session.session_id,
                      opKind: 'fork',
                      keepTargetBoundaryKey: boundaryKey,
                    })
                  }}
                >
                  {currentEnd !== null ? (
                    <option value="">{formatCurrentEndLabel(currentEnd)}</option>
                  ) : (
                    !hasValidCheckpoint && (
                      <option value="" disabled>
                        当前末尾不可分叉
                      </option>
                    )
                  )}
                  {checkpoints.map(c => (
                    <option
                      key={c.checkpoint_id}
                      value={c.checkpoint_id}
                      disabled={!isCheckpointValid(c)}
                    >
                      {formatCheckpointLabel(c)}
                    </option>
                  ))}
                </select>
              </label>
              {forkBlocked && (
                <div className="space-y-2">
                  <p className="text-xs text-secondary">
                    {preview?.blocked_reason || '当前对话暂不可分叉。'}
                  </p>
                  {onNew && (
                    <button
                      type="button"
                      className="editor-button"
                      disabled={busy}
                      onClick={() => void onNew()}
                    >
                      新建空白对话
                    </button>
                  )}
                </div>
              )}
              {pendingAction === 'fork' ? (
                <div className="selection-binding-card space-y-1.5" role="region" aria-label="确认创建分叉对话">
                  <div className="text-xs">原对话：{sessionName}</div>
                  <div className="text-xs">分叉位置：{selectedForkLabel}</div>
                  {selectedSummary && <div className="text-xs">最后一条消息：{selectedSummary}</div>}
                  <div className="text-xs text-secondary">只继承对话历史，继续使用当前项目文件；不会停止原对话任务。</div>
                  <div className="flex flex-wrap gap-2 pt-1">
                    <button
                      type="button"
                      className="editor-button approval-primary-action"
                      disabled={busy || active || session.health !== 'ok' || !canForkSelected}
                      onClick={() => {
                        const options = checkpoint ? { checkpoint_id: checkpoint } : currentEnd?.record_id ? { expected_end_record_id: currentEnd.record_id } : {}
                        const op = activePendingOps.recordBusinessOp({
                          coreInstanceId,
                          workspaceId: workspace,
                          parentSessionId: session.session_id,
                          opKind: 'fork',
                          targetBoundaryKey: checkpoint ? `cp:${checkpoint}` : `end:${currentEnd?.record_id ?? 'none'}`,
                          commandId: commandId('fork'),
                          phase: 'submitted',
                          ...(checkpoint ? { checkpointId: checkpoint } : {}),
                          ...(currentEnd?.record_id && !checkpoint ? { expectedEndRecordId: currentEnd.record_id } : {}),
                        })
                        void executeForkSubmit(op, options)
                      }}
                    >确认开始新对话</button>
                    <button type="button" className="editor-button" disabled={busy} onClick={() => setPendingAction(null)}>取消</button>
                  </div>
                </div>
              ) : (
                <button
                  type="button"
                  className="editor-button"
                  disabled={busy || active || session.health !== 'ok' || !canForkSelected}
                  onClick={() => setPendingAction('fork')}
                >
                  从这条消息开始新对话
                </button>
              )}
            </>
          )}
          <p className="text-xs text-secondary">只继承对话历史，继续使用当前项目文件。</p>
        </section>

        <section className="space-y-2 border-t border-subtle pt-3" aria-label="结束与归档">
          <div className="text-xs text-secondary">结束与归档</div>
          <SessionLifecycleControls
            client={client}
            workspaceId={workspace}
            session={session}
            endRecordId={currentEnd?.record_id ?? null}
            pendingOperations={activePendingOps}
            coreInstanceId={coreInstanceId}
            actionsRes={actionsRes}
            loadingActions={loadingActions}
            actionsError={actionsError}
            onReloadActions={loadActions}
            onActionsUpdated={setActionsRes}
            onLifecycleSuccess={async () => {
              await Promise.all([onChanged(), loadActions()])
            }}
            onError={setError}
            onBusyChange={setBusy}
            onOpenGuidance={
              onInspectRecovery || onOpenWorkflow ? handleGuidance : undefined
            }
            disabled={busy}
            confirmOpen={confirmArchiveOpen}
            onConfirmOpenChange={setConfirmArchiveOpen}
          />
          <p className="text-xs text-secondary">归档只收起历史列表，不影响项目目录中的文件。</p>
        </section>

        <details className="border-t border-subtle pt-2 text-xs text-secondary">
          <summary>技术标识与状态详情</summary>
          <div className="mt-2 space-y-2">
            <p className="break-all font-mono">
              {session.session_id} · {SESSION_LIFECYCLE_LABELS[session.lifecycle] ?? session.lifecycle} ·{' '}
              {SESSION_HEALTH_LABELS[session.health] ?? session.health}
            </p>
            <CopyButton text={session.session_id} label="复制会话 ID" />
          </div>
        </details>
      </div>
    </details>
  )
}
