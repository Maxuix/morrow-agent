import { HistoryAttachments } from './AttachmentPreview'
import { useEffect, useState } from 'react'
import { formatApiError, type ApiClient } from '../api/client'
import type { TimelineItem } from '../api/chat'
import type { FileTarget } from '../state/inspector'
import { MarkdownBody } from './lib/MarkdownBody'
import { agentStopLabel, OUTPUT_LIMIT_CAUSE_LABELS, taskStatusLabel } from './lib/labels'
import { CopyButton } from './lib/markdownParts'
import { TaskResultMessage } from './TaskResultMessage'

export { CopyButton, FileLink, flattenText, safeLink } from './lib/markdownParts'

const outputLimitMessages = {
  provider_length: '模型服务截断了回复。请缩小本次任务范围。',
  message_storage_limit: '回复超过单条消息存储上限。请缩小本次任务范围，将交付拆成更短的部分。',
  tool_cycle_result_budget: '工具结果预算不足。请调大运行策略中的工具结果上限后启动新任务。',
}

/** The one Markdown entry point for chat, results and documents. */
export function Markdown({
  text,
  onOpenFile,
  markCurrentFile = false,
}: {
  text: string
  onOpenFile?: (target: FileTarget) => void
  markCurrentFile?: boolean
}) {
  return <MarkdownBody text={text} onOpenFile={onOpenFile} markCurrentFile={markCurrentFile} />
}

export function ChatMessage({item, client, onTask, onChanges, onOpenFile, onOpenSettings, onDecide, onFollowUp, acceptancePending, changeCount, changeCountHasMore, expanded, onExpand, priorResult}: {item: TimelineItem; client: ApiClient; onTask: (id: string) => void; onChanges?: (id: string, label?: string) => void; onOpenFile?: (target: FileTarget) => void; onOpenSettings?: () => void; onDecide?: (kind: 'accept' | 'resume') => void; onFollowUp?: (result: import('../api/types').TaskResultWire) => void; acceptancePending?: boolean; changeCount?: number | null; changeCountHasMore?: boolean; expanded: boolean; onExpand: () => void; priorResult?: boolean}) {
  const [body, setBody] = useState<string | null>(null); const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [inputExpanded, setInputExpanded] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const nodePrompt = item.kind === 'workflow_node_prompt'
  const correction = item.kind === 'control_input' && item.source.source_kind === 'chat_interaction'
  const messageExpanded = correction || item.kind === 'user_message' || item.kind === 'assistant_message'
  const shouldLoad = typeof item.content !== 'string' && (
    nodePrompt ? inputExpanded : messageExpanded && expanded
  )
  const recordId = item.source.record_id ?? item.content_ref?.split('/').pop()
  const {workspace_id: workspace, session_id: session} = item
  useEffect(() => {
    setBody(null)
    setError(null)
    setLoading(false)
    if (!shouldLoad || !recordId) return
    let cancelled = false
    setLoading(true)
    void client.chatContent(workspace, session, recordId).then(value => {
      if (!cancelled) setBody(value.content)
    }, cause => {
      if (!cancelled) setError(formatApiError(cause, nodePrompt ? '执行输入读取失败，请重试。' : '正文加载失败，请重试'))
    }).finally(() => {
      if (!cancelled) setLoading(false)
    })
    return () => { cancelled = true }
  }, [client, workspace, session, recordId, shouldLoad, nodePrompt, attempt])
  // A result is its own component: it renders the Outcome body, outputs and
  // files instead of the generic mechanism line.
  if (item.kind === 'result') {
    return (
      <TaskResultMessage
        item={item}
        client={client}
        onOpenFile={onOpenFile}
        onTask={onTask}
        onChanges={onChanges}
        onDecide={onDecide}
        onFollowUp={onFollowUp}
        acceptancePending={acceptancePending}
        changeCount={changeCount}
        changeCountHasMore={changeCountHasMore}
        priorResult={priorResult}
      />
    )
  }
  const isUser = correction || item.kind === 'user_message'
  const message = isUser || item.kind === 'assistant_message'
  const content = typeof item.content === 'string' ? item.content : body
  const fact = typeof item.content === 'object' && item.content !== null ? item.content : null
  const taskStatus = fact?.task_outcome ? taskStatusLabel(fact.task_outcome.task_status) : null
  if (fact && (item.kind === 'interruption' || item.kind === 'turn_status') &&
    (fact.stop_code || fact.error_code || fact.http_status || fact.finish_reason === 'cancelled' || fact.finish_reason === 'steered' || fact.finish_reason === 'error' || fact.finish_reason === 'interrupted')) {
    const outputCause = fact.output_limit_cause
    const outputLimit = outputCause && Object.hasOwn(outputLimitMessages, outputCause)
      ? outputLimitMessages[outputCause] : null
    const isModelNotFound = fact.stop_code === 'model_not_found' || fact.error_code === 'model_not_found'
    const isCorruptResponse = fact.error_code === 'corrupt_response'
    // A 404 may refer to the endpoint. Only a model-specific code identifies a missing model.
    const isUnclassifiedInvalid = (fact.stop_code === 'invalid_response' || fact.error_code === 'invalid_response' || fact.http_status === 404) && !isModelNotFound && !isCorruptResponse
    const missingModel = typeof fact.model_id === 'string' && fact.model_id ? fact.model_id : null
    const stop = isModelNotFound
      ? (missingModel ? `找不到模型 ${missingModel}` : '找不到所选模型')
      : isCorruptResponse
        ? '模型响应损坏或格式无效'
        : fact.stop_code
          ? agentStopLabel(fact.stop_code)
          : fact.error_code === 'auth'
            ? agentStopLabel('provider_auth')
            : fact.error_code === 'network'
              ? agentStopLabel('provider_network')
              : fact.error_code === 'timeout'
                ? agentStopLabel('provider_timeout')
                : fact.error_code === 'rate_limit'
                  ? agentStopLabel('provider_rate_limit')
                  : null
    const label = isModelNotFound
      ? (missingModel ? `找不到模型 ${missingModel}` : '找不到所选模型')
      : isCorruptResponse
        ? '模型响应损坏或格式无效'
        : isUnclassifiedInvalid
          ? '模型请求未返回有效结果，请检查模型配置或稍后重试'
          : fact.stop_code === 'provider_tool_replay'
            ? '模型无法续接先前的工具请求。请核对执行记录，再发送一条新消息说明从哪里继续。'
            : fact.stop_code === 'model_output_limit'
              ? (outputLimit ?? '此执行段达到输出或结果保存上限。请缩小本次任务范围。')
                + (fact.finish_reason === 'interrupted' && outputCause !== 'tool_cycle_result_budget' ? '可从安全点继续。' : '')
              : stop ?? (fact.finish_reason === 'steered'
                ? '已收到补充指示，转入下一执行段'
                : fact.finish_reason === 'cancelled'
                  ? '此执行段已取消'
                  : '本次执行未能完成，服务端未提供具体错误分类，请核对执行记录或稍后重试')
    const showCheckModel = Boolean(
      onOpenSettings &&
        (isModelNotFound ||
          isCorruptResponse ||
          isUnclassifiedInvalid ||
          fact.stop_code === 'provider_network' ||
          fact.stop_code === 'provider_auth' ||
          fact.error_code === 'auth' ||
          fact.error_code === 'network'),
    )
    const cause = outputCause && Object.hasOwn(OUTPUT_LIMIT_CAUSE_LABELS, outputCause)
      ? OUTPUT_LIMIT_CAUSE_LABELS[outputCause] : null
    return <article className="chat-message text-sm text-secondary" data-item-id={item.item_id} data-kind={item.kind}>
      <div className="flex flex-wrap items-center gap-2">
        <span>{label}</span>
        {taskStatus && <span> · 任务：{taskStatus}</span>}
        {showCheckModel && (
          <button type="button" className="editor-button" onClick={onOpenSettings}>
            检查模型
          </button>
        )}
      </div>
      {stop && <details className="mt-1 text-xs"><summary>执行段详情</summary><span>{stop}{cause && <> · {cause}</>}</span></details>}
    </article>
  }
  if (nodePrompt) return (
    <details className="chat-message text-xs text-secondary" data-item-id={item.item_id} data-kind={item.kind}
      onToggle={event => { if (!event.currentTarget.open) setInputExpanded(false) }}>
      <summary>节点执行输入</summary>
      {content !== null ? <p className="mt-2 whitespace-pre-wrap break-words">{content}</p>
        : recordId && <button type="button" className="editor-button" disabled={loading} onClick={() => {
          if (inputExpanded) setAttempt(value => value + 1)
          else setInputExpanded(true)
        }}>{loading ? '正在读取…' : '读取执行输入'}</button>}
      {error && <p role="alert">{error}</p>}
    </details>
  )
  return <article data-item-id={item.item_id} data-kind={item.kind} className={`chat-message ${isUser ? 'chat-user' : ''}`}>
    {correction && <strong>运行中纠正</strong>}
    {!isUser && <div className="message-meta"><strong>{item.kind === 'assistant_message' ? 'Morrow' : item.kind === 'tool_activity' ? '工具活动' : item.kind === 'interruption' ? '运行中断' : '轮次结束'}</strong>
      {item.source.task_run_id && <button className="message-task" onClick={() => onTask(item.source.task_run_id!)}>任务 {item.source.task_run_id.slice(-8)}</button>}
      {item.kind === 'assistant_message' && content && <span className="message-copy"><CopyButton text={content}/></span>}
    </div>}
    {message && content !== null && (item.kind === 'assistant_message' ? <Markdown text={content} onOpenFile={onOpenFile}/> : <p className="whitespace-pre-wrap break-words">{content}</p>)}
    {message && content === null && item.content_ref && <button className="editor-button" disabled={loading} onClick={() => {
      if (expanded) setAttempt(value => value + 1)
      else onExpand()
    }}>{loading ? '加载正文…' : '加载完整正文'}</button>}
    {!!item.attachments?.length&&<HistoryAttachments client={client} workspace={item.workspace_id} session={item.session_id} ids={item.attachments.map(a=>a.attachment_id)}/>}
    {fact && <p className="text-sm">{[
      fact.tool_name,
      fact.status,
      fact.disposition,
      fact.stop_code
        ? agentStopLabel(fact.stop_code)
        : fact.finish_reason === 'error'
          ? '执行未完成'
          : fact.finish_reason === 'interrupted'
            ? '已中断'
            : fact.finish_reason === 'cancelled'
              ? '已取消'
              : fact.finish_reason,
    ].filter(Boolean).join(' · ')}
      {taskStatus && <span> · 任务：{taskStatus}</span>}</p>}
    {item.kind === 'interruption' && <p className="mt-1 text-xs text-secondary">回复中断。</p>}
    {error && <p role="alert">{error}</p>}
  </article>
}
