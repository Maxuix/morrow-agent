import { useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient } from '../../api/client'
import { fieldClass } from '../management/styles'
import { commandId } from '../lib/editor'
import { CONNECTION_LABELS } from '../lib/labels'
import type { ConnectionState } from '../../state/sync'

type Status = {
  scope: string
  maintaining: boolean
  blockers: string[]
  backups: string[]
  next_cursor: string | null
}

type Job = {
  status: string
  action: string
  reason?: string
  message?: string
  error?: string
  visibility?: string
  target_name?: string
  result?: {
    preview_digest?: string
    download?: string
    download_status?: string
    download_error?: string
    health?: string
    ok?: boolean
    reasons?: unknown
    [key: string]: unknown
  }
}

const JOB_LABELS: Record<string, string> = {
  running: '执行中',
  completed: '已完成',
  succeeded: '已完成',
  failed: '失败',
  interrupted: '结果不可用',
}

const CODE_LABELS: Record<string, string> = {
  ok: '通过',
  degraded: '需关注',
  needs_repair: '需修复',
  managed_metadata_preserved: '已保留受管元数据',
  managed_reference_preserved: '已保留受管引用',
  global_authority_preserved: '已保留全局引用',
  quarantine_retained: '已移入隔离区',
  unsafe_target_refused: '已拒绝不安全目标',
  target_changed: '目标已变化',
  preview_changed: '预览已过期',
  durability_unconfirmed: '已发布但持久性未确认',
  manifest_capacity_exceeded: '清单超容量上限',
  archive_failed: '下载包生成失败',
  job_result_unavailable: '结果缓存已不可用',
  database_schema_incomplete: '数据库结构不完整',
  database_sidecar_present: '存在数据库辅助文件',
  database_unverified: '数据库未校验',
  manifest_invalid: '清单校验失败',
  file_set_mismatch: '文件集合不一致',
  credentials_present: '检测到凭据文件',
}

const labelCode = (code: unknown) => (typeof code === 'string' ? (CODE_LABELS[code] ?? code) : '未知')

const DATA_ROOT_SCOPE =
  '影响此服务下的所有工作区：此操作作用于当前 Core 的整个数据根，不是当前项目或当前会话。'

type CleanupPreview = {
  digest: string
  rows: Array<[string, string]>
  expired: boolean
  expiresAt: string | null
  reason?: string
}

function isPreviewExpired(preview: CleanupPreview | null): boolean {
  if (!preview) return false
  if (preview.expired) return true
  if (!preview.expiresAt) return false
  const parsed = Date.parse(preview.expiresAt)
  return Number.isFinite(parsed) && Date.now() >= parsed
}

function isConnectionState(value: string | undefined): value is ConnectionState {
  return value === 'connecting' || value === 'live' || value === 'reconnecting'
    || value === 'offline' || value === 'unauthorized'
}

function resultEntries(result: Job['result'] | undefined): Array<[string, string]> {
  if (!result) return []
  const skip = new Set(['preview_digest', 'download'])
  const rows: Array<[string, string]> = []
  for (const [key, value] of Object.entries(result)) {
    if (skip.has(key) || value === undefined || value === null) continue
    if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
      rows.push([key, String(value)])
    } else {
      rows.push([key, Array.isArray(value) ? `${value.length} 项` : '已记录'])
    }
  }
  return rows
}

function eventLabel(event: unknown, index: number): string {
  if (!event || typeof event !== 'object') return `事件 ${index + 1}`
  const r = event as Record<string, unknown>
  const kind = r.event_type ?? r.action ?? r.type ?? r.kind
  const agg = typeof r.aggregate_kind === 'string' && r.aggregate_kind ? r.aggregate_kind : null
  const aid = typeof r.aggregate_id === 'string' && r.aggregate_id ? r.aggregate_id.slice(-8) : null
  const cursor = typeof r.cursor === 'number' || typeof r.cursor === 'string' ? `#${r.cursor}` : null
  const ts = typeof r.created_at === 'string' && r.created_at ? r.created_at.slice(0, 19).replace('T', ' ') : null
  const msg = r.message ?? r.summary
  return [
    cursor,
    typeof kind === 'string' && kind ? kind : `事件 ${index + 1}`,
    agg ? (aid ? `${agg}:${aid}` : agg) : null,
    ts,
    typeof msg === 'string' && msg ? msg : null,
  ].filter(Boolean).join(' · ')
}

/**
 * Structured diagnostics body for the settings page. Backup/cleanup keep the
 * original services and in-place confirmation; raw JSON dumps stay out of the
 * ordinary path. The modal wrapper is unused after this package.
 */
export function DiagnosticsSection({
  client,
  connection,
}: {
  client: ApiClient
  connection?: string
}) {
  const [status, setStatus] = useState<Status | null>(null)
  const [page, setPage] = useState(0)
  const [name, setName] = useState('')
  const [bundle, setBundle] = useState('')
  const [job, setJob] = useState<Job | null>(null)
  const [jobId, setJobId] = useState('')
  const [resumeId, setResumeId] = useState('')
  const [preview, setPreview] = useState<CleanupPreview | null>(null)
  const [after, setAfter] = useState(0)
  const [events, setEvents] = useState<{ events: unknown[]; next_cursor: string | null } | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  const [confirmation, setConfirmation] = useState<Record<string, unknown> | null>(null)
  const [advanced, setAdvanced] = useState(false)
  const retry = useRef<{ key: string; id: string } | null>(null)

  async function refresh() {
    try {
      setStatus(await client.operationQuery<Status>('state/status', { page }))
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : '状态读取失败')
    }
  }

  useEffect(() => { void refresh() }, [client, page])

  useEffect(() => {
    if (!jobId) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      try {
        const result = await client.operationQuery<Job>(`state-jobs/${encodeURIComponent(jobId)}`)
        if (cancelled) return
        setJob(result)
        if (result.status === 'running') {
          timer = setTimeout(() => void poll(), 750)
        } else {
          if (result.action === 'cleanup_preview' && result.result?.preview_digest) {
            const stale = result.result.expired === true || result.result.stale === true
            setPreview({
              digest: result.result.preview_digest,
              rows: resultEntries(result.result),
              expired: stale,
              expiresAt: typeof result.result.expires_at === 'string' ? result.result.expires_at : null,
              reason: stale ? '预览已过期，请重新预览。' : undefined,
            })
          } else if (result.action === 'cleanup' || result.action === 'backup') {
            setPreview(current => current ? { ...current, expired: true, reason: '维护状态已变更，旧预览已失效，请重新预览。' } : null)
          }
          void refresh()
        }
      } catch (cause) {
        if (!cancelled) setError(cause instanceof ApiError ? cause.message : '无法获取维护结果，可核对原请求编号')
      }
    }
    void poll()
    return () => {
      cancelled = true
      if (timer) clearTimeout(timer)
    }
  }, [jobId, client])

  async function execute(body: Record<string, unknown>) {
    const key = JSON.stringify(body)
    if (retry.current?.key !== key) retry.current = { key, id: commandId('state') }
    setPending(true)
    setError('')
    try {
      const result = await client.operationCommand<{ command_id: string }>('state-actions', {
        ...body,
        command_id: retry.current.id,
      })
      setJob({ status: 'running', action: String(body.action) })
      setJobId(result.command_id)
      setResumeId(result.command_id)
      setConfirmation(null)
      retry.current = null
      void refresh()
    } catch (cause) {
      if (body.action === 'cleanup' && cause instanceof ApiError && cause.status === 409) {
        setPreview(current => current ? { ...current, expired: true, reason: '预览已过期，对象或引用已变化，请重新预览。' } : null)
        setConfirmation(null)
      }
      setError(cause instanceof ApiError ? cause.message : '提交结果待核对，请按原编号重试')
      if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500) retry.current = null
    } finally {
      setPending(false)
    }
  }

  const busy = pending || job?.status === 'running'
  const connectionLabel = isConnectionState(connection) ? CONNECTION_LABELS[connection] : (connection || '未知')
  const extraResult = resultEntries(job?.result)
  const previewExpired = isPreviewExpired(preview)
  const cleanupBlocked = Boolean(status?.maintaining) || (status?.blockers.length ?? 0) > 0
  const canConfirmPreview = Boolean(preview) && !previewExpired && !cleanupBlocked

  return (
    <section className="settings-page" aria-label="诊断与维护">
      <div className="settings-content">
        <header className="settings-heading">
          <h2>诊断与维护</h2>
          <p className="diagnostics-scope">{DATA_ROOT_SCOPE}</p>
        </header>

        {error && <p role="alert" className="text-failed">{error}</p>}

        <section className="diagnostics-health" aria-label="连接与存储健康">
          <article className="diagnostics-health-card">
            <h3>连接（只读）</h3>
            <p>{connectionLabel}</p>
            <p className="diagnostics-scope">当前浏览器到 Core 的实时连接。连接正常仅代表通信可用，不代表可直接清理或备份。</p>
          </article>
          <article className="diagnostics-health-card">
            <h3>存储与占用检查（只读）</h3>
            {status ? (
              <>
                <p>{status.maintaining ? '正在维护，新写入已暂停' : '未在维护'}</p>
                <p className="diagnostics-scope">
                  占用工作区 {status.blockers.length} 个。
                  {status.blockers.length === 0
                    ? '当前没有阻塞备份或清理的运行；执行清理前仍须先预览。'
                    : '请先处理下列占用后再备份或清理。'}
                </p>
              </>
            ) : (
              <p>正在读取存储状态…</p>
            )}
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className="editor-button"
                onClick={() => {
                  setPreview(current => current ? { ...current, expired: true, reason: '维护状态已刷新，旧预览已失效，请重新预览。' } : null)
                  void refresh()
                }}
              >
                刷新维护状态
              </button>
              <button type="button" className="editor-button" disabled={busy} onClick={() => void execute({ action: 'doctor' })}>
                运行状态诊断
              </button>
            </div>
          </article>
        </section>

        {status && status.blockers.length > 0 && (
          <section aria-label="修复建议">
            <h3>修复建议</h3>
            <ul className="diagnostics-advice">
              {status.blockers.map(workspace => (
                <li key={workspace}>{workspace}：先停止运行、撤回排队输入或等待附件处理完成</li>
              ))}
            </ul>
          </section>
        )}

        <section className="diagnostics-health-card" aria-label="备份">
          <h3>备份</h3>
          <p className="diagnostics-scope">{DATA_ROOT_SCOPE} 备份不包含凭据。</p>
          <label>备份名称（可留空）
            <input className={fieldClass} aria-label="备份名称" value={name} maxLength={64} onChange={event => setName(event.target.value)} />
          </label>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className="editor-button"
              disabled={busy}
              onClick={() => setConfirmation({ action: 'backup', ...(name ? { name } : {}), confirmed: true })}
            >
              创建完整备份
            </button>
          </div>
          <label>待校验备份目录
            <input
              className={fieldClass}
              aria-label="备份目录"
              placeholder="选择已创建备份，或输入已有 .bundle 目录绝对路径"
              value={bundle}
              onChange={event => setBundle(event.target.value)}
            />
          </label>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="editor-button" disabled={busy || !bundle} onClick={() => void execute({ action: 'verify', bundle })}>
              校验备份
            </button>
          </div>
          <div className="space-y-2">
            {status?.backups.map(item => (
              <button type="button" className="editor-button block break-all" key={item} onClick={() => setBundle(item)}>{item}</button>
            ))}
            {status && status.backups.length === 0 && <p className="diagnostics-scope">暂无已记录备份。</p>}
            {(page > 0 || Boolean(status?.next_cursor)) && (
              <div className="flex gap-2">
                <button type="button" className="editor-button" disabled={!page} onClick={() => setPage(value => value - 1)}>上一页</button>
                <span>第 {page + 1} 页</span>
                <button type="button" className="editor-button" disabled={!status?.next_cursor} onClick={() => setPage(value => value + 1)}>下一页</button>
              </div>
            )}
          </div>
        </section>

        <section className="diagnostics-health-card" aria-label="孤立文件清理">
          <h3>孤立文件清理</h3>
          <p className="diagnostics-scope">{DATA_ROOT_SCOPE} 预览不执行清理；清理只隔离无权威引用的孤立文件，可从隔离区恢复。</p>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="editor-button" disabled={busy} onClick={() => { setPreview(null); setConfirmation(null); void execute({ action: 'cleanup_preview' }) }}>
              预览孤立文件清理
            </button>
            <button
              type="button"
              className="editor-button"
              disabled={busy || !canConfirmPreview}
              onClick={() => {
                if (!preview || previewExpired || cleanupBlocked) return
                setConfirmation({ action: 'cleanup', preview_digest: preview.digest, confirmed: true })
              }}
            >
              按预览清理
            </button>
          </div>
          {preview && (
            <div className="rounded border border-subtle p-3 space-y-1 text-xs" role="status">
              <p><strong>清理目标：</strong>当前服务数据根下无权威引用的孤立文件</p>
              <p><strong>可恢复性：</strong>先移入可恢复隔离区，不直接物理销毁</p>
              <p><strong>预览摘要：</strong>{preview.rows.length > 0 ? preview.rows.map(([k, v]) => `${k}: ${v}`).join(' · ') : `已生成预览（${preview.digest.slice(0, 12)}）`}</p>
              {(previewExpired || cleanupBlocked) && (
                <p className="text-failed" role="alert">
                  {previewExpired ? (preview.reason ?? '预览已过期，不可确认，请重新预览。') : '存在阻塞工作区或维护中，暂不可按此预览清理。'}
                </p>
              )}
            </div>
          )}
        </section>

        {confirmation && (
          <div className="rounded border border-subtle p-3 space-y-2" role="dialog" aria-label="确认维护操作">
            <p><strong>影响范围：</strong>{DATA_ROOT_SCOPE}</p>
            {confirmation.action === 'backup' ? (
              <>
                <p><strong>目标与结果：</strong>备份当前 Core 整个数据根{name ? `（名称：${name}）` : ''}；凭据不包含在备份内。</p>
                <p><strong>可恢复性：</strong>生成独立备份包，可后续校验与恢复。</p>
              </>
            ) : (
              <>
                <p><strong>清理目标：</strong>当前服务数据根下无权威引用的孤立文件。</p>
                <p><strong>预览结果：</strong>{preview?.rows.length ? preview.rows.map(([k, v]) => `${k}: ${v}`).join(' · ') : `预览摘要 ${String(confirmation.preview_digest ?? '').slice(0, 12)}`}</p>
                <p><strong>可恢复性：</strong>仅移入可恢复隔离区；若对象或引用变化或预览已过期，服务端将拒绝执行。</p>
                {(!canConfirmPreview) && (
                  <p className="text-failed" role="alert">当前预览已过期或存在阻塞占用，无法确认清理，请取消后重新预览。</p>
                )}
              </>
            )}
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className="editor-button"
                disabled={busy || (confirmation.action === 'cleanup' && !canConfirmPreview)}
                onClick={() => void execute(confirmation)}
              >
                确认维护操作
              </button>
              <button type="button" className="editor-button" disabled={busy} onClick={() => setConfirmation(null)}>返回检查</button>
            </div>
          </div>
        )}

        {job && (
          <div role="status" className="diagnostics-health-card">
            <p>作业：{job.action} · {JOB_LABELS[job.status] ?? job.status}</p>
            {typeof job.result?.health === 'string' && (
              <p>诊断健康：{labelCode(job.result.health)}</p>
            )}
            {typeof job.result?.ok === 'boolean' && (
              <p>校验结果：{job.result.ok ? '通过' : '未通过'}</p>
            )}
            {Array.isArray(job.result?.reasons) && job.result.reasons.length > 0 && (
              <p>说明：{job.result.reasons.map(labelCode).join('、')}</p>
            )}
            {job.reason && <p>原因：{labelCode(job.reason)}</p>}
            {job.message && <p>{job.message}</p>}
            {job.error && <p className="text-failed">错误：{labelCode(job.error)}{job.target_name ? `（${job.target_name}）` : ''}</p>}
            {job.result?.download_status === 'unconfirmed' && (
              <p className="text-failed">下载包已生成但持久性未确认，请先校验备份。</p>
            )}
            {job.result?.download_status === 'failed' && (
              <p className="text-failed">下载包生成失败（{labelCode(job.result.download_error)}），原备份目录仍保留。</p>
            )}

            {job.result?.download && job.result.download_status !== 'failed' && (
              <>
                <button
                  type="button"
                  className="editor-button"
                  onClick={async () => {
                    try {
                      const blob = await client.stateDownload(job.result!.download!)
                      const url = URL.createObjectURL(blob)
                      const link = document.createElement('a')
                      link.href = url
                      link.download = job.result!.download!
                      link.click()
                      setTimeout(() => URL.revokeObjectURL(url), 1000)
                    } catch (cause) {
                      setError(cause instanceof ApiError ? cause.message : '下载失败')
                    }
                  }}
                >
                  下载已校验备份 ZIP
                </button>
                <p className="diagnostics-scope">
                  原包已校验，不代表解压后的文件状态已核实。权威恢复请优先保留完整 .bundle 目录；若使用此 ZIP 且含可执行 Skill，解压时须保留 Unix 执行权限（如系统 unzip），解压后先运行 morrow state verify-backup 校验再恢复，不会自动批量赋予执行位。
                </p>
              </>
            )}
          </div>
        )}

        <details className="diagnostics-advanced" open={advanced} onToggle={event => setAdvanced((event.target as HTMLDetailsElement).open)}>
          <summary>高级诊断</summary>

          {extraResult.length > 0 && (
            <dl className="asset-fields">
              {extraResult.map(([key, value]) => (
                <div key={key} className="asset-field">
                  <dt>{key}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          )}
          <label>核对已有维护请求
            <input className={fieldClass} aria-label="维护请求编号" value={resumeId} onChange={event => setResumeId(event.target.value)} />
          </label>
          <button
            type="button"
            className="editor-button"
            disabled={!resumeId}
            onClick={() => { setJobId(''); queueMicrotask(() => setJobId(resumeId)) }}
          >
            核对请求
          </button>
          <label>事件起始游标
            <input className={fieldClass} aria-label="事件起始游标" type="number" min={0} value={after} onChange={event => setAfter(Number(event.target.value))} />
          </label>
          <button
            type="button"
            className="editor-button"
            onClick={async () => {
              try {
                setEvents(await client.operationQuery('state/events', { after, limit: 20 }))
              } catch (cause) {
                setError(cause instanceof ApiError ? cause.message : '事件读取失败')
              }
            }}
          >
            读取事件
          </button>
          {events && (
            <>
              {events.events.length === 0
                ? <p>没有更多事件。</p>
                : (
                  <ul className="diagnostics-advice">
                    {events.events.map((event, index) => {
                      const cursor = event && typeof event === 'object' ? (event as Record<string, unknown>).cursor : undefined
                      return <li key={typeof cursor === 'number' || typeof cursor === 'string' ? String(cursor) : index}>{eventLabel(event, index)}</li>
                    })}
                  </ul>
                )}
              <button
                type="button"
                className="editor-button"
                disabled={!events.next_cursor}
                onClick={async () => {
                  const next = Number(events.next_cursor)
                  setAfter(next)
                  try {
                    setEvents(await client.operationQuery('state/events', { after: next, limit: 20 }))
                  } catch {
                    setError('事件读取失败')
                  }
                }}
              >
                下一页事件
              </button>
            </>
          )}
        </details>
      </div>
    </section>
  )
}
