import { useEffect, useRef, useState } from 'react'
import type { ApiClient, TaskArtifactSelectors } from '../../api/client'
import type { CommandEvidencePage, GitReview, ObservedFileState, ReviewedPatch, WorkspaceChange } from '../../api/changes'
import { buttonClass } from '../management/styles'

const reasons: Record<string, string> = {
  unsupported_type: '不支持的文件类型或链接', file_budget: '超过单文件 1 MiB 上限',
  total_budget: '达到单次扫描 8 MiB 上限', sensitive_content: '受保护内容',
  unreadable_or_changed: '无法安全读取或读取时发生变化', sandbox_scope: '命令在隔离快照内执行，未观察 Host 文件',
}
function fileState(value: ObservedFileState) {
  if (value.kind === 'absent') return '不存在'
  if (value.kind === 'unknown') return `未观察：${reasons[value.reason ?? ''] ?? value.reason}`
  return `${value.sha256?.slice(0, 12)} · ${value.byte_size} B · 权限 ${value.mode?.toString(8)}`
}
function observedChange(before: ObservedFileState, after: ObservedFileState) {
  if (before.kind === 'unknown' || after.kind === 'unknown') return '变化未知'
  if (before.kind === 'absent' && after.kind === 'file') return '观察到创建'
  if (after.kind === 'absent' && before.kind === 'file') return '观察到删除'
  return before.sha256 === after.sha256 && before.mode === after.mode ? '两次观察相同' : '观察到变化'
}

export function ChangeDelivery({client, workspaceId, sessionId, params, rows, viewDigest, disabled = false, hasChanges}: {
  client: ApiClient; workspaceId: string; sessionId: string; params: TaskArtifactSelectors
  rows: WorkspaceChange[]; viewDigest: string; disabled?: boolean; hasChanges?: boolean
}) {
  const [open, setOpen] = useState(false)
  const [commands, setCommands] = useState<CommandEvidencePage | null>(null)
  const [git, setGit] = useState<GitReview | null>(null)
  const [patch, setPatch] = useState<ReviewedPatch | null>(null)
  const [outputs, setOutputs] = useState<Record<string, string>>({})
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const gate = useRef(false)
  const epoch = useRef(0)
  const selection = rows.map(r => `${r.change_id}:${r.row_version}`).join(',')
  const currentSelection = useRef(selection)
  currentSelection.current = selection
  useEffect(() => { setPatch(null) }, [selection])
  useEffect(() => {
    epoch.current++
    setGit(null); setCommands(null); setPatch(null); setOutputs({})
  }, [viewDigest])
  useEffect(() => {
    const refresh = () => {epoch.current++; setGit(null); setCommands(null); setPatch(null); setOutputs({})}
    window.addEventListener('morrow:workspace-restored', refresh)
    return () => { epoch.current++; window.removeEventListener('morrow:workspace-restored', refresh) }
  }, [])
  const act = async (work: (current: () => boolean) => Promise<void>) => {
    if (gate.current) return
    const generation = epoch.current
    gate.current = true; setPending(true); setError(null)
    try { await work(() => generation === epoch.current) }
    catch (e) { if (generation === epoch.current) setError((e as Error).message) }
    finally { gate.current = false; setPending(false) }
  }
  const loadCommands = (append = false) => act(async current => {
    setGit(null); setPatch(null)
    const value = await client.changeCommands(workspaceId, sessionId, {...params, ...(append && commands?.next_cursor ? {cursor: commands.next_cursor} : {})})
    if (current()) setCommands(old => append && old ? {...value, items: [...old.items, ...value.items]} : value)
  })
  const loadGit = (staged: boolean) => act(async current => {
    setGit(null); setCommands(null); setPatch(null)
    const value = await client.changeGit(workspaceId, sessionId, {...params, staged: staged ? '1' : '0'})
    if (current()) setGit(value)
  })
  const exportPatch = () => act(async current => {
    setPatch(null); setCommands(null); setGit(null)
    const value = await client.exportReviewedPatch(workspaceId, sessionId, {...params, change_ids: rows.map(r => r.change_id), versions: Object.fromEntries(rows.map(r => [r.change_id, r.row_version]))})
    if (current() && currentSelection.current === selection) setPatch(value)
  })
  const download = () => {
    if (!patch) return
    const url = URL.createObjectURL(new Blob([patch.patch], {type: 'text/x-patch;charset=utf-8'}))
    const link = document.createElement('a')
    link.href = url; link.download = `morrow-reviewed-${patch.patch_digest.slice(0, 12)}.patch`
    link.click(); URL.revokeObjectURL(url)
  }
  const hasUnreviewedSelection = rows.some(r => r.review_state !== 'reviewed')
  const showExport = rows.length > 0 || Boolean(hasChanges)
  const exportDisabledReason = disabled
    ? '当前范围尚未核对完成或有操作进行中，暂不可导出或查询。'
    : rows.length === 0
      ? '需先在文件清单或「更多操作」中选择已审阅记录，才可导出历史补丁（导出不会自动暂存或提交）。'
      : hasUnreviewedSelection
        ? '所选包含未审阅记录：需先标记为已审阅才可导出历史补丁（导出不会自动暂存或提交）。'
        : null
  return <section className="mt-3 min-w-0 border-t border-subtle pt-2.5" aria-label="命令证据与工作区差异">
    <details open={open}>
      <summary
        className="cursor-pointer select-none text-xs font-medium text-secondary"
        onClick={event => {
          event.preventDefault()
          setOpen(value => !value)
        }}
      >
        命令记录与整个工作区 Git / 导出
      </summary>
      {open && (
        <div className="mt-2.5 space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className={buttonClass} disabled={disabled || pending} onClick={() => void loadCommands()}>查看命令与测试证据</button>
            <span className="text-xs text-secondary">整个工作区的 Git 差异（不限当前任务）：</span>
            <button type="button" className={buttonClass} disabled={disabled || pending} onClick={() => void loadGit(false)}>Git 未暂存差异</button>
            <button type="button" className={buttonClass} disabled={disabled || pending} onClick={() => void loadGit(true)}>Git 暂存差异</button>
            {showExport && (
              <button type="button" className={buttonClass} disabled={disabled || pending || rows.length === 0 || hasUnreviewedSelection} title={exportDisabledReason ?? '导出所选已审阅历史版本（不会暂存或提交）'} onClick={() => void exportPatch()}>导出所选已审阅补丁</button>
            )}
          </div>
          {showExport ? (
            <p className="text-xs text-secondary">
              {exportDisabledReason ?? '导出仅包含符合条件的已选已审阅历史版本，不会自动暂存或提交。'}
            </p>
          ) : disabled && (
            <p className="text-xs text-secondary">当前范围尚未核对完成或有操作进行中，暂不可查询命令或工作区 Git。</p>
          )}
          {error && <p role="alert" className="break-words text-xs text-failed">{error}</p>}
          {commands && <div className="space-y-2" aria-label="命令观察记录">
            <p className="text-xs">已加载 {commands.items.length} / {commands.total} 条任务命令证据</p>
            {commands.items.map(e => <article key={e.tool_execution_id} className="min-w-0 space-y-2 rounded-lg border border-subtle p-2 text-xs">
              <h4 className="break-all font-mono">{e.tool_execution_id}</h4>
              <p>{e.started_at} · {e.disposition}</p>
              <p>{e.coverage_message}</p>
              <p role="status" className={e.version_status === 'later_workspace_change' ? 'text-failed' : undefined}>{e.version_status === 'later_workspace_change' ? '该结果早于后续工作区修改，已过期，不可当作当前通过，请重新验证。' : '历史执行证据；未核对当前磁盘版本，不可当作当前测试通过。'}</p>
              <details><summary>记录的命令</summary><pre className="whitespace-pre-wrap break-all">{e.preview.join('\n')}</pre></details>
              {e.commands.map((command, i) => <div key={i} className="min-w-0 space-y-2">
                <p>{command.command_class} · {command.status} · 退出码 {command.exit_code ?? '未知'} · {command.duration_ms} ms</p>
                {command.validation && <p>验证记录：{command.validation.kind} · {command.validation.scope} · {command.validation.status}{command.validation.historical ? ' · 历史版本（已过期）' : ''}</p>}
                {command.observation && <><p>观察窗口：{command.observation.started_at} — {command.observation.finished_at}；声明 {command.observation.files.length} 个文件。</p>
                  <ul className="space-y-2">{command.observation.files.map(file => <li key={file.path} className="min-w-0 break-all rounded border border-subtle p-2">
                    <p className="font-mono">{file.path}</p><p>{observedChange(file.before, file.after)}</p>
                    <p>前：{fileState(file.before)}</p><p>后：{fileState(file.after)}</p>
                  </li>)}</ul></>}
              </div>)}
              {!e.output_artifact_ids.length && <p>没有可读取的持久化命令输出。</p>}
              {e.output_artifact_ids.map(id => <div key={id} className="min-w-0">
                <button type="button" className={buttonClass} disabled={pending} onClick={() => void act(async current => {
                  const value = await client.taskArtifactContent(workspaceId, sessionId, id, params)
                  if (current()) setOutputs(old => ({...old, [id]: (value.content ?? '输出正文不可用') + (value.truncated ? '\n（输出已截断）' : '')}))
                })}>查看命令输出</button>
                {outputs[id] !== undefined && <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all">{outputs[id]}</pre>}
              </div>)}
            </article>)}
            {commands.next_cursor && <button type="button" className={buttonClass} disabled={pending} onClick={() => void loadCommands(true)}>加载更多命令证据</button>}
          </div>}
          {git && <div className="min-w-0 space-y-2 text-xs" aria-label="Git 只读差异">
            {!git.status.repository ? <p>当前工作区不是 Git 仓库。</p> : <>
              <p>整个工作区 Git 状态：暂存 {git.status.staged_count} · 未暂存 {git.status.unstaged_count} · 未跟踪 {git.status.untracked_count} · 冲突 {git.status.conflict_count}</p>
              <p>{git.diff.staged ? 'HEAD → 暂存区（已暂存）' : '暂存区 → 工作区（未暂存）'}；未跟踪文件不在 Git 文本差异内。</p>
              {(git.diff.truncated || git.status.truncated) && <p role="status">Git 结果达到显示上限，仅展示部分内容。</p>}
              <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all font-mono">{git.diff.diff || '此视图没有文本差异。'}</pre>
            </>}
          </div>}
          {patch && <div className="min-w-0 space-y-2 text-xs" aria-label="已审阅历史补丁">
            <p role="status">{patch.message}</p><p className="break-all">摘要：{patch.patch_digest}</p>
            <p>固定版本：{patch.versions.map(v => `${v.change_id} v${v.row_version}`).join('、')}</p>
            {patch.patch ? <>
              <button type="button" className={buttonClass} onClick={download}>下载完整历史补丁</button>
              <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all font-mono">{patch.patch}</pre>
            </> : <p>所选记录无净变化。</p>}
          </div>}
        </div>
      )}
    </details>
  </section>
}
