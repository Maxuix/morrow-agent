import { useEffect, useState } from 'react'
import type { ApiClient } from '../api/client'
import type { WorkflowDefinitionViewWire } from '../api/types'

/**
 * The single Chat entry: an ordinary conversation plus workflow modes chosen
 * from the composer ＋ menu. 工作流编排 → the message becomes the task
 * objective for server-side task-plan generation (slice 5.2); the published
 * workflow picker runs an exact released revision.
 */
export interface WorkflowChoice { workflow_definition_id: string; workflow_revision_id: string }

/** Renders published workflow definitions inside the unified composer selection region. */
export function PublishedWorkflowPicker({client, disabled, selectedId, onChoice, onClose}: {
  client: ApiClient; disabled: boolean; selectedId?: string | null
  onChoice: (choice: WorkflowChoice | null, label: string) => void
  onClose: () => void
}) {
  const [definitions, setDefinitions] = useState<WorkflowDefinitionViewWire[]>([])
  const [more, setMore] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  useEffect(() => {
    let alive = true
    setLoading(true)
    setError('')
    void client.listWorkflowDefinitions().then(page => {
      if (alive) {setDefinitions(page); setMore(page.length === 100)}
    }, (e: Error) => {if (alive) setError(e.message)}).finally(() => {
      if (alive) setLoading(false)
    })
    return () => {alive = false}
  }, [client])
  const choose = (item: WorkflowDefinitionViewWire) => {
    onChoice(
      item.head ? {workflow_definition_id: item.workflow_definition_id, workflow_revision_id: item.head.workflow_revision_id} : null,
      item.source?.name ?? item.workflow_definition_id,
    )
  }
  const available = definitions.filter(item => item.head?.enabled && !item.revoked)
  return (
    <div className="selection-group" role="group" aria-label="已发布工作流列表">
      {available.map(item => {
        const isSelected = selectedId === item.workflow_definition_id
        return (
          <button
            key={item.workflow_definition_id}
            type="button"
            className={`selection-option${isSelected ? ' is-selected' : ''}`}
            disabled={disabled}
            aria-pressed={isSelected}
            onClick={() => choose(item)}
          >
            <span className="selection-option-head">
              <span className="selection-option-title">{item.source?.name ?? item.workflow_definition_id}</span>
              {isSelected && <span className="selection-option-current">✓ 当前</span>}
            </span>
            <span className="selection-option-desc">修订 {item.head?.workflow_revision_id.slice(-8)}</span>
          </button>
        )
      })}
      {loading && <p role="status" className="selection-status-note">正在载入已发布工作流…</p>}
      {!loading && !available.length && !error && (
        <p className="selection-status-note">
          {more ? '当前页没有可用的已发布工作流。' : '没有可用的已发布工作流。'}
        </p>
      )}
      {!available.length && (
        <button type="button" className="editor-button" onClick={onClose}>取消</button>
      )}
      {more && (
        <button
          type="button"
          className="editor-button"
          disabled={disabled || loading}
          onClick={() => {
            setLoading(true)
            setError('')
            void client.listWorkflowDefinitions(definitions.at(-1)?.workflow_definition_id).then(page => {
              setDefinitions(old => [...old, ...page])
              setMore(page.length === 100)
            }, (e: Error) => setError(e.message)).finally(() => setLoading(false))
          }}
        >
          更多已发布工作流
        </button>
      )}
      {error && <p role="alert" className="selection-error">{error}</p>}
    </div>
  )
}
