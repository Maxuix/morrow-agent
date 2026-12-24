import { useRef, useState } from 'react'
import type { ApiClient } from '../api/client'
import type {
  RerunResultWire,
  RunViewWire,
  TaskRunStatus,
  TaskRunWire,
  WorkflowRunWire,
  WorkflowStatus,
} from '../api/types'
import { commandId, commandWasRejected } from './lib/editor'
import { workflowPhaseLabel } from './lib/execution'

/**
 * Run-control action row for the selected run.
 *
 * Pure enablement logic lives in `runControlActions` so it can be tested
 * without rendering; the component only wires buttons to the client. Success
 * messages surface the command result (new budget root, execution nodes) —
 * the sync store's event stream refreshes the run view, so nothing is
 * refetched here.
 */

export type RunActionId = 'pause' | 'resume' | 'cancel' | 'retry' | 'rerun'

export interface RunActionState {
  enabled: boolean
  /** Tooltip reason when disabled; null when enabled. */
  reason: string | null
}

export type RunActionStates = Record<RunActionId, RunActionState>

const disabled = (reason: string): RunActionState => ({ enabled: false, reason })
const enabledState: RunActionState = { enabled: true, reason: null }

const TERMINAL_RUN_STATUSES: ReadonlySet<WorkflowStatus> = new Set([
  'failed',
  'cancelled',
  'completed',
  'superseded',
])

/**
 * Enablement matrix mirroring the server semantics:
 * - pause and cancel use the server's state rules when the event stream
 *   invalidates the last action projection;
 * - resume while draining needs an authoritative pause-point assessment;
 * - retry: failed parent with the root task row loaded (partial rerun — a
 *   NEW child run, never a continuation of the failed one);
 * - rerun: any terminal parent (failed/cancelled/completed/superseded — a
 *   superseded run is still a terminal parent the runtime accepts) with the
 *   root task row loaded (full rerun).
 */
export function runControlActions(
  run: WorkflowRunWire,
  rootTaskStatus: TaskRunStatus | null,
): RunActionStates {
  const { status, pause_requested: pauseRequested } = run

  const canPause = status === 'queued' || status === 'running' || status === 'blocked'
  const cancelling = run.pending_terminal_intent === 'user_cancel'
  const projected = (action: 'pause' | 'resume' | 'cancel', fallback: RunActionState) => {
    if (cancelling) return disabled('已请求取消，等待落定')
    if (run.allowed_actions === undefined) return fallback
    return run.allowed_actions.includes(action)
      ? enabledState
      : disabled(run.unavailable_actions?.[action] ?? '当前无法执行此操作')
  }
  const pause = projected('pause', canPause && !pauseRequested ? enabledState :
    disabled(canPause ? '已请求暂停，等待落定' : '当前状态无法暂停'))
  const resume = projected('resume', status === 'paused' ? enabledState : disabled('当前状态无法继续'))
  const cancel = projected('cancel', TERMINAL_RUN_STATUSES.has(status)
    ? disabled('仅未结束的运行可取消') : enabledState)

  let retry: RunActionState
  if (status !== 'failed') {
    retry = disabled('仅运行失败后可重跑失败节点')
  } else if (rootTaskStatus === 'accepted' || rootTaskStatus === 'abandoned' || rootTaskStatus === 'cancelled') {
    retry = disabled('原任务已关闭')
  } else {
    retry = enabledState
  }

  let rerun: RunActionState
  if (!TERMINAL_RUN_STATUSES.has(status)) {
    rerun = disabled('运行结束（失败/取消/完成/被取代）后可完整重跑')
  } else if (rootTaskStatus === 'accepted' || rootTaskStatus === 'abandoned' || rootTaskStatus === 'cancelled') {
    rerun = disabled('原任务已关闭')
  } else {
    rerun = enabledState
  }

  return { pause, resume, cancel, retry, rerun }
}

/** Inline banner text: ApiError messages pass through as-is (e.g. OCC conflicts). */
export function actionErrorMessage(error: unknown): string {
  if (error instanceof Error) return error.message
  return String(error)
}

/** Result message: new accounting root, never an inherited-output reuse. */
export function rerunResultMessage(result: RerunResultWire): string {
  return result.full ? '已开始完整重跑。' : '已开始重跑失败节点。'
}

function ActionButton({
  action,
  label,
  pending,
  onClick,
  confirm = false,
  description,
}: {
  action: RunActionState
  label: string
  pending: boolean
  onClick: () => void
  confirm?: boolean
  description?: string
}) {
  if (!action.enabled) return null
  return (
    <button
      type="button"
      disabled={!action.enabled || pending}
      onClick={onClick}
      title={description}
      className={`rounded-[8px] border px-2.5 py-1 text-xs transition-colors duration-150 disabled:cursor-not-allowed disabled:opacity-45 ${
        confirm
          ? 'border-failed bg-raised text-failed'
          : 'border-subtle bg-base text-primary hover:border-accent'
      }`}
    >
      {label}
    </button>
  )
}

export function RunControls({
  run,
  runView,
  client,
  rootTask,
  hideLiveControls = false,
  onEditPending,
  hasPendingReplan = false,
}: {
  run: WorkflowRunWire
  runView: RunViewWire | null
  client: ApiClient
  rootTask: TaskRunWire | null
  hideLiveControls?: boolean
  onEditPending?: () => void
  hasPendingReplan?: boolean
}) {
  const rerunIntent = useRef<{ runId: string; full: boolean; commandId: string } | null>(null)
  const [pendingAction, setPendingAction] = useState<RunActionId | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [success, setSuccess] = useState<string | null>(null)
  const [cancelTarget, setCancelTarget] = useState<
    Pick<WorkflowRunWire, 'workflow_run_id' | 'row_version'> | null
  >(null)
  const detailRun = runView?.run.workflow_run_id === run.workflow_run_id ? runView.run : null
  const currentRun = detailRun !== null && detailRun.row_version >= run.row_version ? detailRun : run
  const { workflow_run_id: runId, row_version: runVersion, status } = currentRun
  const confirmCancel = cancelTarget?.workflow_run_id === runId && cancelTarget.row_version === runVersion
  const actions = runControlActions(currentRun, rootTask?.status ?? null)
  const cancelling = !TERMINAL_RUN_STATUSES.has(status) &&
    (pendingAction === 'cancel' || currentRun.pending_terminal_intent === 'user_cancel')
  const pausing = status === 'draining' || ((status === 'running' || status === 'queued') &&
    (pendingAction === 'pause' || currentRun.pause_requested))
  const feedback = workflowPhaseLabel(cancelling ? 'stopping' : pausing ? 'pausing' : null) ?? success
  const busy = pendingAction !== null || cancelling

  async function perform(action: RunActionId, work: () => Promise<string | void>): Promise<void> {
    setPendingAction(action)
    setError(null)
    setSuccess(null)
    try {
      setSuccess((await work()) ?? null)
    } catch (err) {
      setError(actionErrorMessage(err))
    } finally {
      setPendingAction(null)
    }
  }

  const handlePause = () =>
    void perform('pause', async () => {
      await client.pauseRun(runId, commandId('pause'), runVersion)
    })

  const handleResume = () =>
    void perform('resume', async () => {
      await client.resumeRun(runId, commandId('resume'), runVersion)
    })

  const handleCancel = () => {
    if (!confirmCancel) {
      setCancelTarget({ workflow_run_id: runId, row_version: runVersion })
      setSuccess(null)
      return
    }
    setCancelTarget(null)
    void perform('cancel', async () => {
      await client.cancelRun(runId, commandId('cancel'), runVersion)
    })
  }

  const createRerun = (full: boolean) => {
    const action: RunActionId = full ? 'rerun' : 'retry'
    if (busy) return
    const previous = rerunIntent.current
    const command = previous?.runId === runId && previous.full === full ? previous.commandId : commandId('rerun')
    rerunIntent.current = { runId, full, commandId: command }
    void perform(action, async () => {
      try {
        const result = await client.rerunRun(runId, full, command)
        rerunIntent.current = null
        return rerunResultMessage(result)
      } catch (error) {
        if (commandWasRejected(error)) rerunIntent.current = null
        throw error
      }
    })
  }

  const editPendingEnabled = detailRun !== null

  return (
    <div className="mt-3">
      <div className="flex flex-wrap items-center gap-1.5">
        {!hideLiveControls && <><ActionButton
          action={actions.pause}
          label="暂停工作流"
          pending={busy}
          onClick={handlePause}
        />
        <ActionButton
          action={actions.resume}
          label="继续执行"
          pending={busy}
          onClick={handleResume}
        />
        <ActionButton
          action={actions.cancel}
          label={confirmCancel ? '确认取消此运行？' : '停止并取消'}
          pending={busy}
          onClick={handleCancel}
          confirm={confirmCancel}
        /></>}
        {(actions.retry.enabled || actions.rerun.enabled) && <details><summary className="editor-button cursor-pointer">重跑</summary><div className="flex flex-col gap-2 p-2">
        <ActionButton
          action={actions.retry}
          label="重跑失败节点"
          description="重新执行失败步骤"
          pending={busy}
          onClick={() => createRerun(false)}
        />
        <ActionButton
          action={actions.rerun}
          label="完整重跑"
          description="重新执行全部步骤，不复用结果"
          pending={busy}
          onClick={() => createRerun(true)}
        />
        </div></details>}
        {status === 'paused' && hasPendingReplan && (
          <span className="rounded-[8px] border border-blocked px-2 py-0.5 text-xs text-blocked">有待审阅的计划调整</span>
        )}
        {onEditPending !== undefined && editPendingEnabled && (
          <button
            type="button"
            disabled={!editPendingEnabled || busy}
            onClick={onEditPending}
            title={runView === null ? '运行详情未加载' : undefined}
            className="rounded-[8px] border border-subtle bg-base px-2.5 py-1 text-xs text-accent transition-colors duration-150 hover:border-accent disabled:cursor-not-allowed disabled:opacity-45"
          >
            {status === 'paused' && !currentRun.pending_terminal_intent ? '修改后续计划' : '查看运行计划'}
          </button>
        )}
      </div>

      {currentRun.status === 'draining' && !actions.resume.enabled && actions.resume.reason &&
        <p className="mt-2 text-xs text-secondary">{actions.resume.reason}</p>}
      {error !== null && (
        <div role="alert" className="mt-2 rounded-[8px] border border-blocked px-2 py-1 text-xs text-failed">
          {error}
        </div>
      )}
      {feedback !== null && (
        <p role="status" className="mt-2 font-mono text-xs text-secondary">{feedback}</p>
      )}
    </div>
  )
}
