import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import type { ActivityItem, ContentAvailability } from '../../api/activity'
import type { ApiClient } from '../../api/client'
import type { CommandOutputWire, TaskArtifactsWire } from '../../api/types'
import { type ActivityState, type ActivityStore, durationText } from '../../state/activity'
import { inspectorResourceKey, useInspectorResource } from '../../state/inspectorResources'
import { CopyButton } from '../ChatMessage'
import { TASK_STATUS_LABELS } from '../lib/labels'
import { buttonClass } from '../management/styles'
import { EvidenceSourceBar, handleEvidenceRefreshKeyDown } from './EvidenceSourceBar'
import { ArtifactContentPreview, resolveEvidenceScope, selectorParams } from './TaskArtifactsInspector'
import type { InspectorBodyProps } from './InspectorBodyProps'

const COMMAND_TOOLS = new Set(['bash', 'run_command'])
const EMPTY_ACTIVITY: ActivityState = {
  status: 'offline', items: [], content: {}, activity_epoch: '', activity_sequence: 0,
}
const EMPTY_SUBSCRIBE = (_listener: () => void) => () => undefined
const EMPTY_GET_STATE = () => EMPTY_ACTIVITY

function statusLabel(value: string): string {
  const labels: Record<string, string> = {
    preparing: '准备中', waiting: '等待批准', running: '运行中', succeeded: '已完成',
    failed: '失败', cancelled: '已取消', skipped: '已跳过', unknown: '未知状态',
  }
  return labels[value] ?? value
}

function availabilityLabel(value: ContentAvailability): string {
  return {
    live: '实时', evicted: '已按预算淘汰', unsaved: '未持久化', none: '无正文', committed: '已持久化',
  }[value]
}

function isRetentionExpired(data: TaskArtifactsWire): boolean {
  if (data.availability === 'missing') return true
  return Boolean(data.message && /保留期|已过期|已清理|retention|expired/i.test(data.message))
}

function commandInScope(item: ActivityItem, target: InspectorBodyProps['target'], data: TaskArtifactsWire): boolean {
  if (item.kind !== 'tool' || item.payload.kind !== 'tool' || !COMMAND_TOOLS.has(item.payload.tool_name)) return false
  if (target?.workflowRunId && item.identity.workflow_run_id !== target.workflowRunId) return false
  if (target?.taskRunId) {
    if (target.taskRunId !== data.task_run_id) return false
    const run = item.identity.workflow_run_id
    if (run ? !data.workflow_run_ids.includes(run)
      : !data.command_outputs.some(command => command.tool_execution_id === item.identity.tool_execution_id)) return false
  } else if (!target?.workflowRunId && data.workflow_run_ids.length === 1 &&
    item.identity.workflow_run_id !== data.workflow_run_ids[0]) return false
  if (target?.nodeRunId && item.identity.node_run_id !== target.nodeRunId) return false
  return true
}

function LiveCommandRow({ item, text }: { item: ActivityItem; text?: string }) {
  const payload = item.payload.kind === 'tool' ? item.payload : null
  const duration = durationText(item.started_at, item.ended_at ?? null, Date.now())
  const output = text ?? ''
  return <article className="rounded-[8px] border border-subtle bg-raised p-3" data-activity-id={item.activity_id}>
    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1 text-sm"><strong>{payload?.tool_name ?? item.safe_title}</strong><span className="text-secondary">{statusLabel(item.state)}</span><span className="text-xs text-secondary">{duration}</span></div>
    <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs"><dt className="text-secondary">执行摘要</dt><dd>{item.safe_summary ?? item.safe_title}</dd>{payload?.exit_code !== null && payload?.exit_code !== undefined && <><dt className="text-secondary">退出码</dt><dd>{payload.exit_code}</dd></>}</dl>
    {output ? <div className="mt-3 rounded-[8px] border border-subtle bg-base p-2"><div className="flex items-center justify-between text-xs text-secondary"><span>命令输出</span><CopyButton text={output} label="复制输出" /></div><pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-words font-mono text-xs">{output}</pre></div> : <p className="mt-3 text-xs text-secondary">{item.availability === 'live' && (item.state === 'running' || item.state === 'preparing') ? '等待命令输出…' : `输出正文：${availabilityLabel(item.availability)}`}</p>}
  </article>
}

function CommandRow({ item, selected, onSelect }: { item: CommandOutputWire; selected: boolean; onSelect: () => void }) {
  return <li><button type="button" className={`w-full rounded-[8px] border p-3 text-left text-sm ${selected ? 'border-accent bg-raised' : 'border-subtle hover:border-accent'}`} aria-pressed={selected} onClick={onSelect}>
    <span className="flex items-baseline gap-2"><span className="font-medium">第 {item.ordinal} 个命令</span><span className="text-secondary">{item.tool_name}</span><span className="ml-auto text-xs text-secondary">{statusLabel(item.state)}</span></span>
    <span className="mt-1 flex flex-wrap gap-x-2 gap-y-1 text-xs text-secondary"><span>{item.command_class ?? '命令类别未记录'}</span>{item.cwd && <span>{item.cwd}</span>}{item.exit_code !== null ? <span>退出码 {item.exit_code}</span> : <span>退出码未记录</span>}<span>{item.output_availability === 'available' ? '输出可用' : item.output_availability === 'not_persisted' ? '输出未保存' : item.output_availability === 'missing' ? '输出已过保留期或缺失' : item.output_availability === 'corrupt' ? '输出损坏' : '输出暂存'}</span></span>
  </button></li>
}

function PersistentOutput({ data, command, active, client, workspaceId, sessionId, params }: { data: TaskArtifactsWire; command: CommandOutputWire; active: boolean; client: ApiClient; workspaceId: string; sessionId: string; params: ReturnType<typeof selectorParams> }) {
  const artifact = command.output_artifact_id ? data.artifacts.find(item => item.artifact_id === command.output_artifact_id) : undefined
  if (!artifact) {
    return <div className="rounded-[8px] border border-subtle bg-raised p-3 text-sm"><p className="font-medium">命令输出</p><p className="mt-2 text-secondary">{command.message ?? (command.output_availability === 'not_persisted' ? '历史执行只保留元数据，输出正文未保存。' : command.output_availability === 'missing' ? '记录已过保留期或输出正文缺失。' : '输出正文当前不可用。')}</p>{command.output_excerpt && <PreviewText text={command.output_excerpt} truncated={command.output_truncated} />}</div>
  }
  return <ArtifactContentPreview active={active} client={client} workspaceId={workspaceId} sessionId={sessionId} params={{...params, task_run_id: params.task_run_id ?? data.task_run_id ?? undefined}} artifact={artifact} availability={artifact.availability} omissionReason={artifact.omission_reason ?? command.message} contentEncoding={artifact.content_encoding} previewLabel="命令输出" />
}

function PreviewText({ text, truncated }: { text: string; truncated: boolean }) {
  return <div className="mt-3 rounded-[8px] border border-subtle bg-base p-2"><div className="flex items-center justify-between text-xs text-secondary"><span>命令输出{truncated ? '（已截断）' : ''}</span><CopyButton text={text} label="复制输出" /></div><pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-words font-mono text-xs">{text}</pre></div>
}

function Unavailable({ message }: { message: string }) {
  return <section className="flex h-full flex-col overflow-y-auto" aria-label="终端输出" data-inspector-kind="terminal"><h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">终端输出</h2><p className="px-4 pb-4 text-sm text-secondary">{message}</p></section>
}

export function TerminalOutputInspector({ target, active, client, workspaceId, sessionId, currentTaskRunId, activityStore, inspectorStore, evidenceEpoch }: InspectorBodyProps) {
  if (!client || !workspaceId || !sessionId) return <Unavailable message="终端输出需要在已选定的会话中查看。" />
  return <TerminalOutputContent target={target} active={active} client={client} workspaceId={workspaceId} sessionId={sessionId} currentTaskRunId={currentTaskRunId} activityStore={activityStore ?? null} inspectorStore={inspectorStore} evidenceEpoch={evidenceEpoch} />
}

function TerminalOutputContent({ target, active, client, workspaceId, sessionId, currentTaskRunId, activityStore, inspectorStore, evidenceEpoch }: { target: InspectorBodyProps['target']; active: boolean; client: ApiClient; workspaceId: string; sessionId: string; currentTaskRunId: string | null | undefined; activityStore: ActivityStore | null; inspectorStore?: InspectorBodyProps['inspectorStore']; evidenceEpoch?: number }) {
  const params = selectorParams(target, currentTaskRunId)
  const key = inspectorResourceKey('task-artifacts', workspaceId, sessionId, params)
  const resource = useInspectorResource<TaskArtifactsWire>(key, () => client.taskArtifacts(workspaceId, sessionId, params), active)
  const activityState = useSyncExternalStore(activityStore?.subscribe ?? EMPTY_SUBSCRIBE, activityStore?.getState ?? EMPTY_GET_STATE)
  const [filter, setFilter] = useState('')
  const [follow, setFollow] = useState(true)
  const [selected, setSelected] = useState<string | null>(null)
  const prevEpochRef = useRef(evidenceEpoch)
  const outputRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (prevEpochRef.current === evidenceEpoch) return
    prevEpochRef.current = evidenceEpoch
    setSelected(null)
    setFilter('')
    if (active) void resource.reload()
  }, [active, evidenceEpoch, resource])
  const data = resource.data
  const liveItems = useMemo(() => data ? activityState.items.filter(item => commandInScope(item, target, data)) : [], [activityState.items, data, target])
  const commands = useMemo(() => {
    const values = data?.command_outputs ?? []
    const text = filter.trim().toLocaleLowerCase()
    if (!text) return values
    return values.filter(item => [item.tool_name, item.command_class, item.cwd, item.state, item.disposition, item.message].filter(Boolean).join(' ').toLocaleLowerCase().includes(text))
  }, [data?.command_outputs, filter])
  useEffect(() => {
    if (!active || !follow || outputRef.current === null) return
    outputRef.current.scrollTop = outputRef.current.scrollHeight
  }, [active, follow, liveItems.length, activityState.content, commands.length])
  useEffect(() => {
    if (selected && !commands.some(item => `command:${item.tool_execution_id}` === selected)) setSelected(null)
  }, [commands, selected])
  const selectedCommand = selected?.startsWith('command:') ? commands.find(item => `command:${item.tool_execution_id}` === selected) : undefined
  const scope = resolveEvidenceScope(data, target, params, sessionId, {
    loading: resource.loading,
    error: resource.error,
    stale: resource.stale,
    lastUpdatedAt: resource.lastUpdatedAt,
  })
  const taskStatus = data?.status ? (TASK_STATUS_LABELS[data.status as keyof typeof TASK_STATUS_LABELS] ?? data.status) : null
  const returnToLatest = () => {
    setSelected(null)
    setFilter('')
    if (inspectorStore) inspectorStore.clearEvidenceTargets()
    else void resource.reload()
  }
  const hasFilter = filter.trim() !== ''
  const hasCommands = liveItems.length > 0 || (data?.command_outputs.length ?? 0) > 0
  const expired = data ? isRetentionExpired(data) : false
  const isOffline = Boolean(activityStore && activityState.status === 'offline')
  return <section className="flex h-full min-h-0 flex-col overflow-hidden" aria-label="终端输出" data-inspector-kind="terminal" onKeyDown={event => handleEvidenceRefreshKeyDown(event, () => void resource.reload())}>
    <EvidenceSourceBar
      title="终端输出"
      mode={scope.modeLabel}
      scope={scope.scopeLabel}
      ids={scope.fullIds}
      status={taskStatus}
      verification={scope.verification}
      read={scope.readSummary}
      stale={scope.stale}
      pinned={scope.pinned}
      hasError={scope.hasError}
      loading={resource.loading}
      onLatest={inspectorStore ? returnToLatest : undefined}
      onRefresh={() => void resource.reload()}
    />
    {(hasCommands || hasFilter) && (
      <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-subtle px-4 py-2">
        <input
          aria-label="过滤命令输出"
          className="min-w-0 flex-1 rounded-[8px] border border-subtle bg-base px-2 py-1.5 text-xs"
          value={filter}
          onChange={event => setFilter(event.target.value)}
          placeholder="按工具、类别、目录或状态过滤"
        />
        <button
          type="button"
          className={`${buttonClass}${follow ? ' border-accent text-accent' : ''}`}
          aria-pressed={follow}
          onClick={() => {
            const next = !follow
            setFollow(next)
            if (next && outputRef.current) outputRef.current.scrollTop = outputRef.current.scrollHeight
          }}
        >
          自动滚到底部
        </button>
        {!follow && (
          <button
            type="button"
            className={buttonClass}
            onClick={() => {
              setFollow(true)
              if (outputRef.current) outputRef.current.scrollTop = outputRef.current.scrollHeight
            }}
          >
            跳到底部
          </button>
        )}
      </div>
    )}
    {resource.error && <div className="px-4 pt-3"><p role="alert" className="text-sm text-failed">读取失败：{resource.error}</p></div>}
    {scope.mismatchReason && <div className="px-4 pt-3"><p role="alert" className="text-sm text-failed">{scope.mismatchReason}</p></div>}
    {!data && resource.loading && <p role="status" className="p-4 text-sm text-secondary">正在读取命令历史…</p>}
    {data && <div ref={outputRef} className="min-h-0 flex-1 overflow-y-auto px-4 pb-4 pt-3" onScroll={event => { const el = event.currentTarget; const atTail = el.scrollHeight - el.scrollTop - el.clientHeight < 48; if (follow !== atTail) setFollow(atTail) }}>
      <div className="space-y-3">
        {liveItems.length > 0 && <section aria-label="实时命令执行"><h3 className="text-xs font-medium text-secondary">实时执行</h3><div className="mt-2 space-y-2">{liveItems.map(item => <LiveCommandRow key={item.activity_id} item={item} text={item.activity_id in activityState.content ? activityState.content[item.activity_id].text : undefined} />)}</div></section>}
        {commands.length > 0 && <section aria-label="历史命令输出"><h3 className="text-xs font-medium tracking-wide text-secondary">历史命令输出 · {commands.length}</h3><ul className="mt-2 space-y-2">{commands.map(item => <CommandRow key={item.tool_execution_id} item={item} selected={selected === `command:${item.tool_execution_id}`} onSelect={() => setSelected(`command:${item.tool_execution_id}`)} />)}</ul></section>}
        {liveItems.length === 0 && commands.length === 0 && !resource.error && (
          hasFilter ? (
            <div className="flex flex-wrap items-center gap-2 text-sm text-secondary">
              <span>筛选无匹配：没有符合“{filter.trim()}”的命令输出。</span>
              <button type="button" className={buttonClass} onClick={() => setFilter('')}>清除筛选</button>
            </div>
          ) : expired ? (
            <p className="text-sm text-secondary">命令记录已过保留期{data.message ? `：${data.message}` : '，历史命令输出已清理。'}</p>
          ) : isOffline ? (
            <p role="status" className="text-sm text-secondary">实时输出已断开，当前暂无可显示的命令输出。</p>
          ) : (
            <p className="text-sm text-secondary">本次暂无命令</p>
          )
        )}
        {isOffline && hasCommands && <p role="status" className="text-xs text-secondary">实时输出已断开，仅显示已记录的命令。</p>}
        {selectedCommand && <section aria-label="选中命令输出"><div className="flex items-baseline justify-between gap-2"><h3 className="text-sm font-medium">第 {selectedCommand.ordinal} 个命令的输出</h3><span className="text-xs text-secondary">{selectedCommand.disposition}</span></div><div className="mt-2"><PersistentOutput data={data} command={selectedCommand} active={active} client={client} workspaceId={workspaceId} sessionId={sessionId} params={params} /></div></section>}
      </div>
    </div>}
    {!data && !resource.loading && !resource.error && <p role="status" className="p-4 text-sm text-secondary">本次暂无命令</p>}
  </section>
}
