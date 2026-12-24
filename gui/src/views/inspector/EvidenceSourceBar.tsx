import { useState, type KeyboardEvent } from 'react'
import { formatTimestamp } from '../lib/labels'
import { buttonClass } from '../management/styles'

export type EvidenceIdEntry = readonly [string, string]

export const idEntries = (items: readonly (readonly [string, string | null | undefined])[]): EvidenceIdEntry[] =>
  items.filter((item): item is EvidenceIdEntry => Boolean(item[1]))

export const shortId = (id: string | null | undefined) => (!id ? '' : id.length <= 10 ? id : id.slice(-8))

export const formatReadSummary = (
  loading: boolean,
  error: string | null,
  stale: boolean,
  hasData: boolean,
  at: number | null,
) =>
  loading ? '读取中…'
    : error ? (hasData ? '未更新' : '读取失败')
    : stale ? '待更新'
    : at ? `已读取 ${formatTimestamp(new Date(at).toISOString())}`
    : hasData ? '已读取' : '待读取'

/** 面板键盘快捷键：焦点在面板内非输入控件时按 R 触发手动刷新。 */
export function handleEvidenceRefreshKeyDown(
  event: KeyboardEvent<HTMLElement>,
  onRefresh?: () => void,
) {
  if (!onRefresh || event.metaKey || event.ctrlKey || event.altKey) return
  if (event.key !== 'r' && event.key !== 'R') return
  const target = event.target as HTMLElement | null
  if (target && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))) {
    return
  }
  event.preventDefault()
  onRefresh()
}

/** 统一证据页签来源栏：标题与关键状态直接展示，正常归属核对与读取时间收入“来源详情”，异常就地展开。 */
export function EvidenceSourceBar({
  title,
  mode,
  scope,
  ids = [],
  status,
  verification,
  read,
  boundaryNote,
  stale,
  pinned,
  hasError,
  conflict,
  hasUpdate = false,
  compact = false,
  loading,
  onLatest,
  onRefresh,
}: {
  title?: string | null
  mode: string
  scope?: string | null
  ids?: EvidenceIdEntry[]
  status?: string | null
  verification?: string | null
  read?: string | null
  boundaryNote?: string | null
  stale?: boolean
  pinned?: boolean
  hasError?: boolean
  conflict?: string | null
  hasUpdate?: boolean
  compact?: boolean
  loading?: boolean
  onLatest?: () => void
  onRefresh?: () => void
}) {
  const [open, setOpen] = useState(false)
  const abnormal = Boolean(hasError || stale || conflict || hasUpdate)
  const summaryParts = [mode, scope, status]
    .filter((part): part is string => Boolean(part))
    .filter((part, index, list) => part !== title && list.indexOf(part) === index)
  const abnormalParts = abnormal
    ? [verification, read]
        .filter((part): part is string => Boolean(part))
        .filter((part, index, list) => !summaryParts.includes(part) && list.indexOf(part) === index)
    : []
  const hasDetails = Boolean(verification || read || boundaryNote || ids.length > 0 || onRefresh)
  return (
    <header className="min-w-0 shrink-0 border-b border-subtle px-3 py-2 text-xs">
      <div className={`flex min-w-0 flex-wrap gap-x-2 gap-y-1.5 ${compact ? 'items-center justify-between' : 'items-start justify-between'}`}>
        <div className="min-w-0 flex-1 basis-40">
          {title && <h2 className="break-words text-sm font-medium">{title}</h2>}
          <p className={`${title ? 'mt-1 ' : ''}flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5 text-secondary`}>
            <span className="min-w-0 break-words">{summaryParts.join(' · ')}</span>
            {abnormalParts.map(part => (
              <span key={part} className={`min-w-0 break-words ${hasError || conflict ? 'font-medium text-failed' : 'font-medium'}`}>
                · {part}
              </span>
            ))}
          </p>
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {(pinned || hasUpdate) && onLatest && (
            <button type="button" className={buttonClass} onClick={onLatest}>
              {hasUpdate ? '有更新 · 查看最新任务' : '查看最新任务'}
            </button>
          )}
          {hasError && onRefresh && (
            <button type="button" className={buttonClass} disabled={loading} onClick={onRefresh}>
              {loading ? '重试中…' : '重试'}
            </button>
          )}
          {hasDetails && (
            <button type="button" className={buttonClass} aria-expanded={open} onClick={() => setOpen(v => !v)}>
              {open ? '收起详情' : '来源详情'}
            </button>
          )}
        </div>
      </div>
      {open && hasDetails && (
        <div className="mt-2 min-w-0 space-y-2 rounded-[8px] border border-subtle bg-base p-2 text-xs text-secondary">
          {(verification || read) && (
            <div className="flex flex-wrap gap-x-2 gap-y-1">
              {verification && <span>核对结果：{verification}</span>}
              {read && <span>读取状态：{read}</span>}
            </div>
          )}
          {boundaryNote && <p className="break-words">{boundaryNote}</p>}
          {ids.length > 0 && (
            <div className="font-mono break-all">
              {ids.map(([k, v]) => <div key={`${k}:${v}`}>{k}：{v}</div>)}
            </div>
          )}
          {onRefresh && (
            <div>
              <button
                type="button"
                className={buttonClass}
                disabled={loading}
                title="手动刷新当前内容（快捷键 R）"
                onClick={onRefresh}
              >
                {loading ? '刷新中…' : '刷新'}
              </button>
            </div>
          )}
        </div>
      )}
      {conflict && (
        <p role={hasError && !hasUpdate ? 'alert' : 'status'} className={`mt-2 rounded-[8px] border border-subtle bg-base p-2 text-xs break-words ${hasUpdate ? 'text-secondary' : 'text-failed'}`}>
          {conflict}
        </p>
      )}
    </header>
  )
}
