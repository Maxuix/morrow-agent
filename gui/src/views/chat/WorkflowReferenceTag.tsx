import { Suspense, type RefObject } from 'react'
import type { ApiClient } from '../../api/client'
import { retryableLazy } from '../../components/retryableLazy'
import type { DraftWorkflow } from '../../state/chat'
import { ComposerSelectionShell } from './ComposerSelectionArea'
import type { ComposerSelectionController } from './useComposerSelection'

const PublishedWorkflowPicker = retryableLazy(() => import('../ChatWorkflowInput').then(
  module => ({default: module.PublishedWorkflowPicker}),
))

export function WorkflowPlusMenuItem({
  disabled,
  onClick,
}: {
  disabled: boolean
  onClick: () => void
}) {
  return (
    <button type="button" role="menuitem" className="selection-option" disabled={disabled} onClick={onClick}>
      <span className="selection-option-head">
        <span className="selection-option-title">使用已发布工作流</span>
      </span>
    </button>
  )
}

export function WorkflowReferenceTag({
  value,
  open,
  disabled,
  regionId,
  chipRef,
  onToggle,
  onClear,
}: {
  value: DraftWorkflow | null
  open: boolean
  disabled: boolean
  regionId?: string
  chipRef?: RefObject<HTMLButtonElement | null>
  onToggle: () => void
  onClear: () => void
}) {
  if (!value) return null
  return (
    <span className="composer-chip-wrap">
      <button
        ref={chipRef}
        type="button"
        className={`composer-chip${open ? ' is-open' : ''}`}
        aria-expanded={open}
        aria-controls={open ? regionId : undefined}
        disabled={disabled}
        title="点击更换已发布工作流"
        onClick={onToggle}
      >
        {value.label || value.reference.workflow_definition_id}
      </button>
      <button
        type="button"
        className="composer-chip-close"
        aria-label="取消指定工作流，恢复普通对话"
        disabled={disabled}
        onClick={onClear}
      >
        ×
      </button>
    </span>
  )
}

export function WorkflowPickerPanel({
  client,
  value,
  disabled,
  selection,
  onChange,
}: {
  client: ApiClient
  value: DraftWorkflow | null
  disabled: boolean
  selection: ComposerSelectionController
  onChange: (value: DraftWorkflow | null) => void
}) {
  const onClose = () => selection.close({ restoreFocus: 'trigger' })
  return (
    <ComposerSelectionShell
      selection={selection}
      title="选择已发布工作流"
      role="dialog"
      align="left"
      onClose={selection.isSheet ? () => selection.close({ restoreFocus: 'textarea' }) : onClose}
    >
      <Suspense fallback={<span role="status" className="selection-status-note">正在加载工作流…</span>}>
        <PublishedWorkflowPicker
          client={client}
          disabled={disabled}
          selectedId={value?.reference.workflow_definition_id ?? null}
          onChoice={(reference, label) => {
            onChange(reference ? { reference, label } : null)
            onClose()
          }}
          onClose={onClose}
        />
      </Suspense>
    </ComposerSelectionShell>
  )
}

export function UncertainMessageBar({
  label,
  pending,
  onRetry,
  onDiscard,
}: {
  label: string
  pending: boolean
  onRetry: () => void
  onDiscard: () => void
}) {
  return (
    <div className="chat-queued">
      <span>{label}</span>
      <button type="button" className="editor-button" disabled={pending} onClick={onRetry}>核对并重试原消息</button>
      <button type="button" className="editor-button" disabled={pending} onClick={onDiscard}>核对并放弃未接纳消息</button>
    </div>
  )
}
