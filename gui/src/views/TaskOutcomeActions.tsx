import { useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { TaskAcceptanceCandidate } from '../api/chat'
import type { TaskRunStatus, TaskRunWire } from '../api/types'
import { commandId } from './lib/editor'

export interface TaskOutcomeAction {
  kind: 'accept' | 'resume'
  label: string
  hint: string
}

/** Actions offered for a finished task outcome: accept it, or send it back for correction. */
export function taskOutcomeActions(status: TaskRunStatus): TaskOutcomeAction[] {
  if (status !== 'ready_for_acceptance') return []
  return [
    {
      kind: 'accept',
      label: '接受结果',
      hint: '接受结果并结束任务',
    },
    {
      kind: 'resume',
      label: '退回修正',
      hint: '退回修正',
    },
  ]
}

type ActionTask = Pick<TaskRunWire, 'task_run_id' | 'row_version' | 'status'>

export function selectedAcceptanceTask(candidates: TaskAcceptanceCandidate[], selectedId: string | null) {
  return selectedId === null
    ? candidates.length === 1 ? candidates[0] : undefined
    : candidates.find(({task}) => task.task_run_id === selectedId)
}

export function applyTaskOutcomeAction(client: ApiClient, task: ActionTask, kind: TaskOutcomeAction['kind']) {
  const id = commandId(kind === 'accept' ? 'task_accept' : 'task_resume')
  return kind === 'accept'
    ? client.acceptTask(task.task_run_id, task.row_version, id)
    : client.resumeTask(task.task_run_id, task.row_version, id)
}

/** Shared task-result action surface used by the Inspector. */
export function TaskOutcomeActions({
  client,
  task,
  disabledReason = null,
  onChanged,
}: {
  client: ApiClient
  task: ActionTask | null
  disabledReason?: string | null
  onChanged?: (task: TaskRunWire) => void
}) {
  const [pendingAction, setPendingAction] = useState<TaskOutcomeAction['kind'] | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  if (task === null) return null
  const actions = taskOutcomeActions(task.status)
  if (actions.length === 0) return null

  const run = async (kind: TaskOutcomeAction['kind']) => {
    if (disabledReason) return
    setPendingAction(kind)
    setActionError(null)
    try {
      const updated = await applyTaskOutcomeAction(client, task, kind)
      onChanged?.(updated)
    } catch (error) {
      setActionError(error instanceof ApiError ? error.message : '操作失败，请重试。')
    } finally {
      setPendingAction(null)
    }
  }

  return (
    <div className="mt-3 rounded-[10px] border border-subtle bg-raised p-4" aria-label="结果处理">
      <h3 className="text-xs font-medium tracking-wide text-secondary">结果处理</h3>

      <div className="mt-3 flex flex-wrap gap-2">
        {actions.map((action) => (
          <button
            key={action.kind}
            type="button"
            disabled={pendingAction !== null || Boolean(disabledReason)}
            title={disabledReason || action.hint}
            onClick={() => void run(action.kind)}
            className={`rounded-[8px] border px-3 py-1.5 text-sm transition-colors duration-150 disabled:cursor-not-allowed disabled:opacity-55 ${
              action.kind === 'accept'
                ? 'border-accent text-accent hover:bg-base'
                : 'border-subtle text-primary hover:border-accent'
            }`}
          >
            {pendingAction === action.kind ? '处理中…' : action.label}
          </button>
        ))}
      </div>
      {disabledReason && <p role="status" className="mt-2 text-xs text-secondary">{disabledReason}</p>}
      {actionError !== null && <p role="alert" className="mt-2 text-xs text-failed">{actionError}</p>}
    </div>
  )
}
