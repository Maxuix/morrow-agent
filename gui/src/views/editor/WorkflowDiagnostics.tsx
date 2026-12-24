import type { WorkflowDraftDiagnosticWire } from '../../api/types'
import { diagnosticSummary, presentDiagnostic, uniqueDiagnostics } from './diagnostics'

export function WorkflowDiagnostics({
  diagnostics,
  onSelectNode,
  onSelectEdge,
  onSelectDiagnostic,
}: {
  diagnostics: WorkflowDraftDiagnosticWire[]
  onSelectNode?: (nodeId: string) => void
  onSelectEdge?: (edgeId: string) => void
  onSelectDiagnostic?: (item: WorkflowDraftDiagnosticWire) => void
}) {
  const unique = uniqueDiagnostics(diagnostics)
  if (unique.length === 0) return null
  const ordered = [...unique].sort((left, right) => Number(right.severity === 'error') - Number(left.severity === 'error'))
  return (
    <section id="workflow-diagnostics-summary" className="workflow-diagnostics-summary" aria-label="工作流校验结果">
      <div className="workflow-canvas-heading">
        <div>
          <h2>检查摘要</h2>
        </div>
        <span className="workflow-summary-hint" role="status" aria-live="polite">{diagnosticSummary(diagnostics)}</span>
      </div>
      <ul>
        {ordered.map((item, index) => {
          const view = presentDiagnostic(item)
          const key = `${item.code}:${item.node_id ?? ''}:${item.edge_id ?? ''}:${index}`
          const canLocate = onSelectDiagnostic !== undefined
            || (item.edge_id !== null && onSelectEdge !== undefined)
            || (item.edge_id === null && item.node_id !== null && onSelectNode !== undefined)
          const buttonLabel = item.edge_id !== null
            ? '查看连接'
            : item.node_id !== null
              ? '查看步骤'
              : '定位问题'
          return (
            <li key={key} className={item.severity === 'error' ? 'is-error' : 'is-warning'}>
              <div className="workflow-diagnostic-heading flex flex-wrap items-center justify-between gap-2">
                <strong className="min-w-0 break-words">{view.severityLabel} · {view.targetLabel}</strong>
                {canLocate && (
                  <button
                    type="button"
                    className="workflow-link-button"
                    onClick={() => {
                      if (onSelectDiagnostic !== undefined) {
                        onSelectDiagnostic(item)
                        return
                      }
                      if (item.edge_id !== null && onSelectEdge !== undefined) {
                        onSelectEdge(item.edge_id)
                        return
                      }
                      if (item.node_id !== null && onSelectNode !== undefined) {
                        onSelectNode(item.node_id)
                      }
                    }}
                  >
                    {buttonLabel}
                  </button>
                )}
              </div>
              <p className="break-words whitespace-normal">{view.title}</p>
              <p className="workflow-field-help break-words whitespace-normal">{view.guidance}</p>
              <details className="workflow-technical-details">
                <summary>Core 说明 · {item.code}</summary>
                <p className="break-words whitespace-normal">{view.detail}</p>
              </details>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
