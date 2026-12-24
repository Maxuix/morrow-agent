import { createContext, useContext } from 'react'
import { Handle, Position, type Node, type NodeProps } from '@xyflow/react'
import { StatusDot } from '../../components/StatusDot'
import { effectiveNodeDisplay } from '../lib/execution'
import type { GraphNodeModel } from '../lib/graph'
import type { StepDisplayModel } from '../editor/display'

export type MorrowFlowNode = Node<GraphNodeModel, 'morrowNode'>

export const SelectedNodeContext = createContext<string | null | undefined>(undefined)

/**
 * Shared node card for run and plan-review graphs: raised card, status dot +
 * text label (never color alone), title (plan) / mono node_id (run), model in
 * secondary text, delivery/approval/error badges. Colors come from the Warm
 * Paper tokens via Tailwind.
 */
export function MorrowNode({ data, selected }: NodeProps<MorrowFlowNode>) {
  const controlledSelectedId = useContext(SelectedNodeContext)
  const isSelected = controlledSelectedId === undefined ? selected : controlledSelectedId === data.node_id
  const display = effectiveNodeDisplay(data.status, data.execution)
  return (
    <div
      className={`w-52 rounded-[10px] border bg-raised px-3 py-2 shadow-none transition-colors duration-150 ${
        isSelected ? 'border-accent' : (data.errorCount ?? 0) > 0 ? 'border-failed' : 'border-subtle'
      }`}
    >
      <NodePort type="target" />
      <div className="flex items-center gap-2">
        <StatusDot status={display.status} label={display.label} className="text-xs" />
        {data.approval_pending && (
          <span className="rounded-[8px] border border-blocked px-1 py-0.5 text-[10px] text-blocked">
            待审批
          </span>
        )}
        {(data.errorCount ?? 0) > 0 && (
          <span className="rounded-[8px] border border-failed px-1 py-0.5 text-[10px] text-failed">
            校验错误 {data.errorCount}
          </span>
        )}
        {data.finalDelivery === true && (
          <span className="rounded-[8px] border border-accent px-1 py-0.5 text-[10px] text-accent">
            最终交付
          </span>
        )}
        {data.attempt > 1 && (
          <span className="ml-auto font-mono text-[10px] text-secondary">尝试 {data.attempt}</span>
        )}
      </div>
      {data.title ? (
        <div className="mt-1 truncate text-xs font-medium text-primary">{data.title}</div>
      ) : null}
      <div className="mt-1 font-mono text-xs text-primary">{data.node_id}</div>
      {data.agentLabel !== undefined && data.agentLabel !== null && (
        <div className="mt-0.5 truncate text-[11px] text-secondary">{data.agentLabel}</div>
      )}
      {data.model !== null && (
        <div className="mt-0.5 truncate text-[11px] text-secondary">{data.model}</div>
      )}
      {data.objective !== null && (
        <div className="mt-1 line-clamp-2 whitespace-pre-wrap text-[11px] text-secondary">
          {data.objective}
        </div>
      )}
      <NodePort type="source" />
    </div>
  )
}



interface EditorNodeData extends Record<string, unknown> {
  model: StepDisplayModel
  error: boolean
  warning: boolean
  locked: boolean
  onSelect: () => void
}

export type EditorFlowNode = Node<EditorNodeData, 'editorNode'>

function statusText(model: StepDisplayModel, error: boolean, warning: boolean, locked: boolean): string {
  if (error) return '有错误'
  if (warning) return '有提醒'
  if (locked) return '已锁定'
  if (model.agentAvailability !== 'available') return '助手不可用'
  return '可编辑'
}

function EditorNode({ id, data, selected }: NodeProps<EditorFlowNode>) {
  const controlled = useContext(SelectedNodeContext)
  const isSelected = controlled === undefined ? selected : controlled === id
  const status = statusText(data.model, data.error, data.warning, data.locked)
  return (
    <div
      className={`workflow-node-card ${data.error ? 'is-error' : data.warning ? 'is-warning' : ''} ${isSelected ? 'is-selected' : ''}`}
      role="button"
      tabIndex={0}
      aria-label={data.model.cardTitle}
      onClick={data.onSelect}
      onKeyDown={event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          event.stopPropagation()
          data.onSelect()
        }
      }}
    >
      <NodePort type="target" />
      <div className="workflow-node-card-topline">
        <span className="workflow-node-status">{status}</span>
        {data.model.duplicateTitle && <span className="truncate" title={data.model.nodeId}>{data.model.nodeId}</span>}
      </div>
      <strong className="workflow-node-title" title={data.model.fullTitle}>{data.model.title}</strong>
      <span className="workflow-node-agent">{data.model.agentName}</span>
      {data.model.agentAvailability !== 'available' && (
        <span className="workflow-node-warning">请检查助手版本</span>
      )}
      <NodePort type="source" />
    </div>
  )
}


export const canvasNodeTypes = { morrowNode: MorrowNode, editorNode: EditorNode }

function NodePort({ type }: { type: 'target' | 'source' }) {
  return <Handle type={type} position={type === 'target' ? Position.Left : Position.Right} className="!bg-subtle" />
}
