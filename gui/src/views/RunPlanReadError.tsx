import { ApiError } from '../api/client'
import { safeErrorMessage } from './editor/diagnostics'

export interface RunPlanErrorInfo {
  kind: 'missing' | 'transient' | 'invalid'
  title: string
  hint: string
  canRetry: boolean
}

export function classifyRunPlanError(error: unknown, retryAvailable: boolean): RunPlanErrorInfo {
  if (error instanceof ApiError) {
    if (error.status === 404 || error.status === 410) {
      return {
        kind: 'missing',
        title: '运行链接已失效或不存在',
        hint: '未找到对应的运行记录，请返回上一页或从对话重新打开。',
        canRetry: false,
      }
    }
    if (error.status === 401) {
      return {
        kind: 'missing',
        title: '当前无权查看该运行',
        hint: '访问凭据无效或无权限查看该运行，请返回后重新打开。',
        canRetry: false,
      }
    }
    if (error.status === 403) {
      if (error.code === 'cross_workspace') {
        return {
          kind: 'missing',
          title: '当前工作区无法查看该运行',
          hint: '该运行不属于当前工作区，请返回或切换工作区后再查看。',
          canRetry: false,
        }
      }
      return {
        kind: 'missing',
        title: '当前无法查看该运行',
        hint: '请返回核对当前项目或访问权限，确认后再重新打开。',
        canRetry: false,
      }
    }
    if (error.status === 0 || error.status === 408 || error.status === 429 || error.status >= 500) {
      return {
        kind: 'transient',
        title: '暂时无法读取运行计划',
        hint: '服务暂时不可用或连接中断，请重试读取或先返回。',
        canRetry: retryAvailable,
      }
    }
  } else if (error instanceof Error) {
    return {
      kind: 'transient',
      title: '暂时无法读取运行计划',
      hint: safeErrorMessage(error, '网络或服务暂时不可用，请重试读取或先返回。'),
      canRetry: retryAvailable,
    }
  }
  return {
    kind: 'invalid',
    title: '无法读取此运行的计划',
    hint: '当前数据缺少可展示的步骤图，可重试读取或返回运行详情。',
    canRetry: retryAvailable,
  }
}

export function RunPlanReadError({
  error,
  retrying = false,
  onRetry,
  onBack,
}: {
  error?: unknown
  retrying?: boolean
  onRetry?: () => void
  /** Omit when an enclosing PageScaffold already provides the back action. */
  onBack?: () => void
}) {
  const info = classifyRunPlanError(error, onRetry !== undefined)
  const hasActions = (info.canRetry && onRetry !== undefined) || onBack !== undefined
  return (
    <section className="m-4 rounded-[10px] border border-subtle bg-raised p-4 text-xs" role="status" aria-label="运行计划读取状态">
      <h2 className="text-sm font-medium text-primary">{info.title}</h2>
      <p className="mt-1 text-secondary">{info.hint}</p>
      {hasActions && (
        <div className="mt-3 flex flex-wrap gap-2">
          {info.canRetry && onRetry && (
            <button type="button" className="editor-button border-accent text-accent" disabled={retrying} onClick={onRetry}>
              {retrying ? '正在重试…' : '重试读取'}
            </button>
          )}
          {onBack && (
            <button type="button" className="editor-button" onClick={onBack}>
              返回
            </button>
          )}
        </div>
      )}
    </section>
  )
}
