import type { TaskAcceptanceCandidate } from '../../api/chat'
import { outcomeSummary } from '../lib/outcomePresentation'
import { taskOutcomeActions, type TaskOutcomeAction } from '../TaskOutcomeActions'

function taskLabel(candidate: TaskAcceptanceCandidate) {
  if (!candidate.summary) return candidate.workflow_run_id ? '工作流结果' : '对话任务'
  const text = outcomeSummary(candidate.summary, candidate.task.status).slice(0, 80)
  return text === '待验收' ? '' : text
}

export function ChatAcceptanceBar({
  candidates,
  selected,
  pending,
  changeCount,
  changeCountHasMore = false,
  onChanges,
  onSelect,
  onDecide,
}: {
  candidates: TaskAcceptanceCandidate[]
  selected: TaskAcceptanceCandidate | null
  pending: boolean
  changeCount?: number | null
  changeCountHasMore?: boolean
  onChanges?: (taskRunId: string, label?: string) => void
  onSelect: (id: string | null) => void
  onDecide: (kind: TaskOutcomeAction['kind']) => void
}) {
  if (candidates.length === 0) return null
  const singleSummary = candidates.length === 1 && selected ? taskLabel(selected) : ''
  const hasChanges = (changeCount ?? 0) > 0 || changeCountHasMore
  const showChangeButton = Boolean(selected && hasChanges && onChanges)
  const changeLabel = `查看 ${changeCount ?? 0}${changeCountHasMore ? '+' : ''} 个文件的改动`
  return <div className="chat-acceptance-bar" role="group" aria-label="待验收">
    {candidates.length === 1 && selected ? (
      <span className="chat-acceptance-status">
        <strong>执行完成，等待验收</strong>
        {singleSummary && <span> · {singleSummary}</span>}
        {hasChanges && !showChangeButton && (
          <span className="chat-result-changes"> · {changeCount}{changeCountHasMore ? '+' : ''} 个文件的改动</span>
        )}
      </span>
    ) : (
      <select aria-label="待验收任务" className="workspace-input" disabled={pending}
        value={selected?.task.task_run_id ?? ''} onChange={event => onSelect(event.target.value || null)}>
        <option value="">选择待验收任务</option>
        {candidates.map(candidate => {
          const detail = taskLabel(candidate)
          return <option key={candidate.task.task_run_id} value={candidate.task.task_run_id}>
            {detail || (candidate.workflow_run_id ? '工作流结果' : '对话任务')} · {candidate.task.task_run_id.slice(-8)}
          </option>
        })}
      </select>
    )}
    <div className="chat-acceptance-actions">
      {showChangeButton && selected && onChanges && (
        <button type="button" className="editor-button approval-primary-action" disabled={pending} onClick={() => onChanges(selected.task.task_run_id, singleSummary || undefined)}>
          {changeLabel}
        </button>
      )}
      {selected && taskOutcomeActions(selected.task.status).map(action =>
        <button key={action.kind} type="button" className={`editor-button${action.kind === 'accept' && !showChangeButton ? ' approval-primary-action' : ''}`} title={action.hint}
          disabled={pending} onClick={() => onDecide(action.kind)}>{action.label}</button>)}
    </div>
  </div>
}
