import { DraftStorage, OUTBOX_KEY } from '../state/chat'
import type { ConnectionState } from '../state/sync'
import { CONNECTION_LABELS } from './lib/labels'
import { CopyButton } from './lib/markdownParts'

export function redactTechnicalDetail(raw: string): string {
  return raw
    .replace(/(Bearer\s+)[A-Za-z0-9._~+/=-]+/gi, '$1<redacted>')
    .replace(/\b(sk|rk|pk|key)-[A-Za-z0-9_-]{6,}/gi, '$1-<redacted>')
    .replace(/([?&](?:token|api_key|key|secret|auth)=)[^&\s]+/gi, '$1<redacted>')
    .replace(/(["']?(?:token|secret|password|api_key|authorization)["']?\s*[:=]\s*["']?)[^\s"',}]+/gi, '$1<redacted>')
}

export function summarizeLocalDraftState(storage?: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'> | null): {
  draftCount: number
  outboxCount: number
  summary: string
} {
  if (!storage) {
    return {
      draftCount: 0,
      outboxCount: 0,
      summary: '',
    }
  }
  let draftCount = 0
  let outboxCount = 0
  try {
    const drafts = new DraftStorage(storage).entries()
    draftCount = Object.values(drafts).filter(text => text.trim().length > 0).length
  } catch {
    draftCount = 0
  }
  try {
    const outbox = JSON.parse(storage.getItem(OUTBOX_KEY) ?? '{}') as unknown
    if (outbox && typeof outbox === 'object' && !Array.isArray(outbox)) {
      outboxCount = Object.keys(outbox).length
    }
  } catch {
    outboxCount = 0
  }
  if (draftCount === 0 && outboxCount === 0) {
    return {
      draftCount: 0,
      outboxCount: 0,
      summary: '',
    }
  }
  const parts: string[] = []
  if (draftCount > 0) {
    parts.push(`浏览器标签页已保留 ${draftCount} 份未发草稿`)
  }
  if (outboxCount > 0) {
    parts.push(`另有 ${outboxCount} 条已发送消息待核对`)
  }
  return {
    draftCount,
    outboxCount,
    summary: `${parts.join('，')}。`,
  }
}

/**
 * Connection honesty: `reconnecting` / `offline` are visible and textual,
 * never just a color. The banner is a polite live region so screen readers
 * announce transitions.
 */
export function ConnectionBanner({
  connection,
  onRetry,
  storage,
  unknownTasksCount = 0,
  technicalDetail,
}: {
  connection: ConnectionState
  onRetry: () => void
  storage?: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'> | null
  unknownTasksCount?: number
  technicalDetail?: string
}) {
  const draftState = connection === 'offline' ? summarizeLocalDraftState(storage) : null
  const detailText = redactTechnicalDetail(
    technicalDetail || `connection=${connection}; pending_tasks=${unknownTasksCount}; status=unreachable`,
  )

  return (
    <div aria-live="polite" role="status">
      {connection === 'reconnecting' && (
        <div className="border-b border-subtle bg-raised px-4 py-2 text-sm text-secondary">
          {CONNECTION_LABELS.reconnecting}
        </div>
      )}
      {connection === 'offline' && (
        <div className="grid gap-1.5 border-b border-subtle bg-raised px-4 py-2.5 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <strong className="text-failed">暂时连不上本地服务</strong>
            <button
              type="button"
              onClick={onRetry}
              className="editor-button approval-primary-action"
            >
              重试连接
            </button>
          </div>
          <p className="text-xs text-secondary">
            连接恢复前无法确认任务状态。不会自动重发。
          </p>
          {draftState?.summary && (
            <p className="text-xs text-secondary">{draftState.summary}</p>
          )}
          <details className="text-xs text-secondary">
            <summary>技术详情</summary>
            <div className="mt-1 flex flex-wrap items-center justify-between gap-2">
              <span className="font-mono break-all">{detailText}</span>
              <CopyButton text={detailText} label="复制技术详情" />
            </div>
          </details>
        </div>
      )}
      {connection === 'unauthorized' && (
        <div className="border-b border-failed bg-raised px-4 py-2 text-sm" role="alert">
          <span className="font-medium text-failed">会话令牌无效或已过期。</span>{' '}
          <span className="text-secondary">
            请在终端重新运行 <span className="font-mono text-primary">morrow gui</span>{' '}
            并使用新打开的页面。
          </span>
        </div>
      )}
    </div>
  )
}
