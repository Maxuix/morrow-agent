import { useState } from 'react'
import { formatApiError, type ApiClient } from '../api/client'
import type { TimelineItem } from '../api/chat'
import type { TaskResultFileWire, TaskResultWire } from '../api/types'
import type { FileTarget } from '../state/inspector'
import { CopyButton, Markdown } from './ChatMessage'
import { outcomeSummary } from './lib/outcomePresentation'
import { taskStatusLabel } from './lib/labels'

/**
 * One durable TaskOutcome, rendered as the answer it actually produced.
 *
 * The result item already carried the Outcome identity; what was missing was
 * the readable body, the declared outputs and the files. Nothing here is
 * inferred from the current task: every field comes from the server-side
 * projection of that Outcome, and an old Core without the projection still
 * renders the existing entry point instead of a new capability switch.
 */

const ROLE_LABELS: Record<TaskResultFileWire["role"], string> = {
  delivery: "交付文件",
  output: "节点输出",
  generated: "生成文件",
  changed: "相关变更",
  related: "相关产物",
}

const AVAILABILITY_LABELS: Record<string, string> = {
  available: "可预览",
  staging: "发布中",
  missing: "正文缺失",
  corrupt: "正文损坏",
  unavailable: "暂不可用",
}

/** Status text for one result; a failed run never claims success. */
export function resultStatusLabel(result: TaskResultWire): string {
  if (result.task_status === "failed") return "未成功 · 失败"
  if (result.task_status === "cancelled") return "未成功 · 已取消"
  if (result.result_status === "needs_revision") return "需要修改"
  if (result.task_status === "ready_for_acceptance") return "执行完成，等待验收"
  return taskStatusLabel(result.task_status)
}

/**
 * Result file → one file-open target, or null when nothing can be opened.
 *
 * A recorded change path is the current workspace file; a registered Artifact
 * is immutable history. The two are never conflated: only an Artifact with a
 * trusted current path offers "打开当前文件".
 */
export function resultFileTarget(
  file: TaskResultFileWire,
  taskRunId: string,
): FileTarget | null {
  if (file.role === "changed") {
    return file.path === null ? null : { kind: "workspace", path: file.path }
  }
  if (file.artifact_id === null) {
    return file.path === null ? null : { kind: "workspace", path: file.path }
  }
  return {
    kind: "artifact",
    artifactId: file.artifact_id,
    label: file.label,
    path: file.path,
    taskRunId,
  }
}

export function TaskResultMessage(props: Parameters<typeof ResultBody>[0]) {
  const {item} = props
  return <ResultBody key={JSON.stringify([item.workspace_id, item.session_id, item.item_id, item.result?.body_ref?.record_id])} {...props}/>
}

function ResultBody({
  item,
  client,
  onOpenFile,
  onTask,
  onChanges,
  onDecide,
  onFollowUp,
  acceptancePending = false,
  changeCount,
  changeCountHasMore = false,
  priorResult = false,
}: {
  item: TimelineItem
  client: ApiClient
  onOpenFile?: (target: FileTarget) => void
  onTask: (id: string) => void
  onChanges?: (id: string, label?: string) => void
  onDecide?: (kind: 'accept' | 'resume') => void
  onFollowUp?: (result: TaskResultWire) => void
  acceptancePending?: boolean
  changeCount?: number | null
  changeCountHasMore?: boolean
  priorResult?: boolean
}) {
  const result = item.result ?? null
  const [full, setFull] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [expanded, setExpanded] = useState(false)
  if (result === null) return <p role="alert">任务结果数据缺失，请刷新对话。</p>
  const body = expanded ? full : result.body?.text ?? null
  const recordedStatus = resultStatusLabel(result)
  const status = priorResult && result.task_status === 'ready_for_acceptance' ? '此前待验收' : recordedStatus
  const summary = outcomeSummary(result.summary, result.task_status)
  const resultChangedPaths = new Set(
    result.files.filter(file => file.role === 'changed').map(file => file.path ?? file.label),
  )
  const effectiveChangeCount = Math.max(changeCount ?? 0, resultChangedPaths.size)
  const hasKnownChanges = effectiveChangeCount > 0 || changeCountHasMore
  const changesUnknown = changeCount === null && !hasKnownChanges
  const hasChanges = hasKnownChanges || changesUnknown
  const rawLabel = summary && summary !== recordedStatus && summary !== '待验收' && summary !== '执行完成，等待验收'
    ? summary.split('\n')[0].trim().slice(0, 28)
    : undefined
  const changeTargetLabel = rawLabel || undefined
  const showChangeAction = hasChanges && onChanges !== undefined
  const changeActionLabel = hasKnownChanges
    ? `查看 ${effectiveChangeCount}${changeCountHasMore || changeCount === null ? '+' : ''} 个文件的改动`
    : '查看代码变更'
  const canAcceptInline = !priorResult && result.task_status === 'ready_for_acceptance' && onDecide !== undefined
  const loadFull = () => {
    if (result.body_ref === null) return
    if (full !== null) { setExpanded(true); return }
    setLoading(true)
    setError(null)
    void client
      .chatContent(item.workspace_id, item.session_id, result.body_ref.record_id)
      .then(
        value => { setFull(value.content); setExpanded(true) },
        cause => setError(formatApiError(cause, "完整结果读取失败，请重试。")),
      )
      .finally(() => setLoading(false))
  }
  return (
    <article className="chat-message chat-result" data-kind="result" data-item-id={item.item_id}>
      <div className="message-meta">
        <strong>任务结果</strong>
        <span className="chat-result-status">{status}</span>
        {hasKnownChanges && !showChangeAction && (
          <span className="chat-result-changes">
            {effectiveChangeCount}{changeCountHasMore || changeCount === null ? '+' : ''} 个文件的改动
          </span>
        )}
        {item.source.task_run_id && (
          <button className="message-task" onClick={() => onTask(item.source.task_run_id!)}>
            任务 {item.source.task_run_id.slice(-8)}
          </button>
        )}
      </div>
      {body !== null ? <Markdown text={body} onOpenFile={onOpenFile} markCurrentFile /> : (
        summary !== recordedStatus && summary !== '待验收' && summary !== '执行完成，等待验收' && (
          <p className="whitespace-pre-wrap font-serif text-sm leading-relaxed">{summary}</p>
        )
      )}
      {result.body_ref && (
        <div className="mt-1 flex items-center gap-2 text-xs text-secondary">
          {body !== null && <span>{expanded ? "完整结果正文" : result.body?.content_complete ? "结果正文" : "结果正文（摘录）"}</span>}
          {!result.body?.content_complete && <button type="button" className="editor-button" disabled={loading}
            aria-expanded={expanded} onClick={expanded ? () => setExpanded(false) : loadFull}>
            {loading ? "加载中…" : expanded ? "收起完整结果" : "查看完整结果"}
          </button>}
          {body !== null && <CopyButton text={body} label="复制结果" />}
        </div>
      )}
      {result.sections.map(section => (
        <section key={section.label} className="mt-2">
          <h4 className="text-xs text-secondary">{section.label}</h4>
          {section.kind === "text" ? (
            <p className="whitespace-pre-wrap text-sm">{section.items.join("\n")}</p>
          ) : (
            <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
              {section.items.map((line, index) => <li key={index}>{line}</li>)}
            </ul>
          )}
        </section>
      ))}
      {result.files.length > 0 && (
        <section className="mt-2" aria-label="结果文件">
          <h4 className="text-xs text-secondary">结果文件</h4>
          <ul className="mt-1 space-y-1">
            {result.files.map((file, index) => {
              const target = resultFileTarget(file, result.task_run_id)
              const disabled = target === null || onOpenFile === undefined
              const opensCurrentWorkspaceFile = target?.kind === 'workspace'
              return (
                <li key={`${file.artifact_id ?? file.path ?? index}`} className="flex flex-wrap items-baseline gap-2 text-sm">
                  <button
                    type="button"
                    className="chat-file-link"
                    disabled={disabled}
                    title={
                      target === null
                        ? "该结果没有可打开的文件正文"
                        : opensCurrentWorkspaceFile
                          ? "查看当前工作区文件（非本次历史差异）"
                          : "在右侧打开"
                    }
                    onClick={() => { if (target !== null && onOpenFile) onOpenFile(target) }}
                  >
                    {file.label}
                  </button>
                  <span className="text-xs text-secondary">
                    {opensCurrentWorkspaceFile ? "查看当前文件 · " : ""}
                    {ROLE_LABELS[file.role]}
                    {" · "}
                    {AVAILABILITY_LABELS[file.availability] ?? file.availability}
                    {file.role === "delivery" && file.mime ? ` · ${file.mime}` : ""}
                    {file.role === "delivery" && file.resource_count
                      ? ` · ${file.resource_count} 个依赖`
                      : ""}
                    {file.note ? ` · ${file.note}` : ""}
                  </span>
                </li>
              )
            })}
          </ul>
        </section>
      )}
      {result.notes.length > 0 && (
        <ul className="mt-2 space-y-1 text-xs text-secondary">
          {result.notes.map((note, index) => <li key={index}>{note}</li>)}
        </ul>
      )}
      {(showChangeAction || canAcceptInline || onFollowUp) && (
        <div className="chat-result-actions">
          {hasChanges && onChanges && (
            <button
              type="button"
              className={hasKnownChanges ? "editor-button approval-primary-action" : "editor-button"}
              onClick={() => onChanges(result.task_run_id, changeTargetLabel)}
            >
              {changeActionLabel}
            </button>
          )}
          {canAcceptInline && (
            <>
              <button
                type="button"
                className={hasKnownChanges && showChangeAction ? "editor-button" : "editor-button approval-primary-action"}
                disabled={acceptancePending}
                onClick={() => onDecide('accept')}
              >
                {acceptancePending ? '处理中…' : '接受结果'}
              </button>
              <button
                type="button"
                className="editor-button"
                disabled={acceptancePending}
                onClick={() => onDecide('resume')}
              >
                退回修正
              </button>
            </>
          )}
          {onFollowUp && (
            <button type="button" className="editor-button" onClick={() => onFollowUp(result)}>
              追问此结果
            </button>
          )}
        </div>
      )}
      {error && <p role="alert" className="text-sm text-failed">{error}</p>}
    </article>
  )
}
