import type { WorkflowDraftDiagnosticWire } from '../../api/types'
import type { DraftCheckState, DraftSaveState } from '../../state/workflowDraft'
import { draftStalenessBlocksFreeze } from '../lib/editor'
import { diagnosticSummary, uniqueDiagnostics } from './diagnostics'

export type PublishDraftStatus = 'draft' | 'validating' | 'valid' | 'invalid' | 'rejected' | 'frozen'

function saveLabel(state: DraftSaveState, dirty: boolean): string {
  if (state === 'scheduled') return '等待保存'
  if (state === 'saving') return '保存中…'
  if (state === 'failed') return '保存失败'
  if (state === 'conflict') return '保存冲突'
  if (state === 'unknown') return '结果待核对'
  if (state === 'saved' && !dirty) return '已保存'
  return dirty ? '未保存' : '待保存'
}

function checkLabel(state: DraftCheckState, status: PublishDraftStatus): string {
  if (state === 'checking' || status === 'validating') return '检查中'
  if (state === 'passed') return '检查通过'
  if (state === 'warning') return '有提醒'
  if (state === 'blocked' || status === 'invalid' || status === 'rejected') return '有阻断问题'
  return '尚未检查'
}

export function publishBlockReason({
  status,
  saveState,
  checkState,
  dirty,
  staleReasons,
  unresolved,
}: {
  status: PublishDraftStatus
  saveState: DraftSaveState
  checkState: DraftCheckState
  dirty: boolean
  staleReasons: string[]
  unresolved: boolean
}): string | null {
  if (status === 'frozen') return '这个模板版本已发布。再次编辑会创建新草稿。'
  if (status === 'rejected') return '草稿已被拒绝，请创建新草稿。'
  if (unresolved || saveState === 'conflict' || saveState === 'unknown') return '保存结果需要先核对服务器版本；本地内容仍保留。'
  if (dirty || saveState === 'scheduled' || saveState === 'saving') return '仍有本地修改，发布前会先保存并检查最新内容。'
  if (draftStalenessBlocksFreeze(staleReasons)) return '模板当前版本已变化，请重新核对后再发布。'
  if (staleReasons.length > 0) return '助手目录已更新，发布时会校验所选助手。'
  if (status === 'invalid' || checkState === 'blocked') return '存在阻断问题；请先修复后再发布。'
  if (status !== 'valid' || checkState === 'idle') return '请先检查草稿的定义配置。'
  return null
}

export function PublishReview({
  status,
  frozenRevisionId,
  saveState,
  checkState,
  dirty,
  staleReasons,
  diagnostics,
  busy,
  unresolved,
  serverVersionAvailable,
  message,
  onCheck,
  onUpdateDefinition,
  onPublish,
  onReconcile,
  onUseServer,
  onNewDraft,
  onLocateIssues,
}: {
  status: PublishDraftStatus
  frozenRevisionId: string | null
  saveState: DraftSaveState
  checkState: DraftCheckState
  dirty: boolean
  staleReasons: string[]
  diagnostics: WorkflowDraftDiagnosticWire[]
  busy: boolean
  unresolved: boolean
  serverVersionAvailable: boolean
  message: string | null
  onCheck: () => void
  onUpdateDefinition: () => void
  onPublish: () => void
  onReconcile: () => void
  onUseServer: () => void
  onNewDraft: () => void
  onLocateIssues?: () => void
}) {
  const terminal = status === 'frozen' || status === 'rejected'
  const canCheck = !busy && !terminal && !unresolved
  const canUpdate = !busy && !terminal && !dirty && !unresolved && (checkState === 'passed' || checkState === 'warning')
  const canPublish = !busy && !terminal && !unresolved && status === 'valid'
    && !draftStalenessBlocksFreeze(staleReasons)
    && (dirty || checkState === 'passed' || checkState === 'warning')
  const reason = publishBlockReason({ status, saveState, checkState, dirty, staleReasons, unresolved })
  const uniqueIssues = uniqueDiagnostics(diagnostics)
  return (
    <section className="workflow-publish-review workflow-canvas-toolbar flex-wrap" aria-label="发布审核">
      {message !== null && !['草稿已保存并检查。', '版本已发布。'].includes(message) && <span role="status" className="text-xs text-secondary whitespace-normal break-words">{message}</span>}
      <span className={`workflow-status-pill workflow-status-${status}`}>
        {terminal ? (status === 'frozen' ? '已发布' : '已拒绝') : dirty || saveState !== 'saved' ? saveLabel(saveState, dirty) : checkLabel(checkState, status)}
      </span>
      {frozenRevisionId && <details className="text-xs"><summary>技术诊断信息</summary><span className="break-all">发布版本 · {frozenRevisionId}</span></details>}
      {uniqueIssues.length > 0 && (
        onLocateIssues ? (
          <button type="button" className="editor-button border-blocked text-blocked" onClick={onLocateIssues}>
            {uniqueIssues.length} 项问题 · 查看并定位
          </button>
        ) : (
          <span className="text-xs text-secondary whitespace-normal break-words">{diagnosticSummary(uniqueIssues)}</span>
        )
      )}
      {reason !== null && !terminal && <span className="text-xs text-blocked whitespace-normal break-words">{reason}</span>}
      <div className="flex flex-wrap items-center gap-2">
        {terminal ? <button type="button" className="editor-button border-accent text-accent" disabled={busy} onClick={onNewDraft}>创建新草稿继续编辑</button> : <>
          <button type="button" className="editor-button" disabled={!canCheck} onClick={onCheck}>检查草稿</button>
          <button type="button" className="editor-button border-accent text-accent" disabled={!canPublish} onClick={onPublish}>发布模板版本</button>
        </>}
        {unresolved && <>
          <button type="button" className="editor-button" disabled={busy} onClick={onReconcile}>核对服务器结果</button>
          {serverVersionAvailable && <button type="button" className="editor-button" disabled={busy} onClick={onUseServer}>采用服务器版本</button>}
        </>}
      </div>
      {!terminal && <details className="text-xs text-secondary">
        <summary className="cursor-pointer">高级操作</summary>
        <p className="mt-2 mb-1">保存模板配置到目录。已发布版本继续用于运行。</p>
        <button type="button" className="editor-button" disabled={!canUpdate} onClick={onUpdateDefinition}>更新模板配置</button>
      </details>}
    </section>
  )
}
