import { useCallback, useEffect, useMemo, useRef } from 'react'
import { applyNodeChanges, useEdgesState, useNodesState, type Edge, type NodeChange, type Viewport } from '@xyflow/react'
import type { AgentDefinitionViewWire, WorkflowDefinitionSourceWire, WorkflowDraftDiagnosticWire, WorkflowStatus } from '../../api/types'
import { layeredPositions } from '../lib/graph'
import { nodeIsLocked, preserveCanvasPositions } from '../lib/editor'
import { canvasScopeKey, readCanvasUiState, updateCanvasUiState } from '../editor/canvasState'
import { buildStepDisplayModels } from '../editor/display'
import type { EditorFlowNode } from './CanvasNodes'

export interface DefinitionCanvasModelProps {
  source: WorkflowDefinitionSourceWire
  diagnostics: WorkflowDraftDiagnosticWire[]
  agents: AgentDefinitionViewWire[]
  disabled: boolean
  nodeStatuses: Record<string, WorkflowStatus>
  selectedNodeId: string | null
  scope?: { workspaceId: string; draftId: string }
  arrangeSignal: number
  onSelectNode: (nodeId: string) => void
}

// The edge reconnection handles need space between adjacent 198px cards.
const EDITOR_GRID_X = 248
const EDITOR_GRID_Y = 112

function positionFor(
  layers: ReturnType<typeof layeredPositions>,
  cached: ReturnType<typeof readCanvasUiState>,
): Record<string, { x: number; y: number }> {
  return Object.fromEntries(Array.from(layers, ([id, {layer, row}]) => [
    id, cached?.positions[id] ?? {x: layer * EDITOR_GRID_X, y: row * EDITOR_GRID_Y},
  ]))
}

function diagnosticSets(diagnostics: WorkflowDraftDiagnosticWire[]) {
  return {
    errors: new Set(diagnostics.flatMap(item => item.severity === 'error' && item.node_id !== null ? [item.node_id] : [])),
    warnings: new Set(diagnostics.flatMap(item => item.severity === 'warning' && item.node_id !== null ? [item.node_id] : [])),
    edges: new Set(diagnostics.flatMap(item => item.edge_id === null ? [] : [item.edge_id])),
  }
}

export function useDefinitionCanvas({
  source, agents, diagnostics, disabled, nodeStatuses, selectedNodeId, scope, arrangeSignal, onSelectNode,
}: DefinitionCanvasModelProps) {
  const cacheKey = canvasScopeKey(scope)
  const cached = useMemo(() => readCanvasUiState(cacheKey), [cacheKey])
  const displayModels = useMemo(() => buildStepDisplayModels(source, agents), [source, agents])
  const displayById = useMemo(() => new Map(displayModels.map(model => [model.nodeId, model])), [displayModels])
  const sets = useMemo(() => diagnosticSets(diagnostics), [diagnostics])
  const layers = useMemo(() => layeredPositions(source.nodes.map(node => node.node_id), source.edges), [source.nodes, source.edges])
  const flowNodes = useMemo<EditorFlowNode[]>(() => {
    const positions = positionFor(layers, cached)
    const readingOrder = [...layers].sort(([, a], [, b]) => a.layer - b.layer || a.row - b.row)
    return readingOrder.map(([id]) => ({
      id,
      type: 'editorNode',
      position: positions[id]!,
      data: {
        model: displayById.get(id)!,
        error: sets.errors.has(id),
        warning: sets.warnings.has(id),
        locked: disabled || nodeIsLocked(nodeStatuses[id]),
        onSelect: () => onSelectNode(id),
      },
    }))
  }, [cached, disabled, displayById, layers, nodeStatuses, onSelectNode, sets])
  const flowEdges = useMemo<Edge[]>(() => source.edges.map(edge => {
    const id = `${edge.from_node_id}->${edge.to_node_id}`
    return {
      id, source: edge.from_node_id, target: edge.to_node_id,
      label: '完成后继续',
      reconnectable: !disabled && !nodeIsLocked(nodeStatuses[edge.to_node_id]),
      ariaLabel: `${displayById.get(edge.from_node_id)?.cardTitle ?? edge.from_node_id} 到 ${displayById.get(edge.to_node_id)?.cardTitle ?? edge.to_node_id} 的控制依赖`,
      className: sets.edges.has(id) ? 'workflow-edge is-error' : 'workflow-edge',
    }
  }), [disabled, displayById, nodeStatuses, sets.edges, source.edges])
  const [nodes, setNodes] = useNodesState<EditorFlowNode>(flowNodes)
  const [edges, setEdges, onEdgesChange] = useEdgesState(flowEdges)
  const lastArrangeSignal = useRef(arrangeSignal)

  useEffect(() => {
    setNodes(current => preserveCanvasPositions(flowNodes, current))
  }, [flowNodes, setNodes])
  useEffect(() => setEdges(flowEdges), [flowEdges, setEdges])

  const savePositions = useCallback((next: EditorFlowNode[]) => {
    updateCanvasUiState(cacheKey, current => ({
      positions: Object.fromEntries(next.map(node => [node.id, node.position])),
      viewport: current?.viewport ?? null,
      selectedNodeId,
    }))
  }, [cacheKey, selectedNodeId])

  const handleNodesChange = useCallback((changes: NodeChange<EditorFlowNode>[]) => {
    setNodes(current => {
      const next = applyNodeChanges(changes, current) as EditorFlowNode[]
      if (changes.some(change => change.type === 'position' && change.dragging === false)) savePositions(next)
      return next
    })
  }, [savePositions, setNodes])

  const handleViewportChange = useCallback((viewport: Viewport) => {
    updateCanvasUiState(cacheKey, current => ({
      positions: current?.positions ?? {},
      viewport,
      selectedNodeId,
    }))
  }, [cacheKey, selectedNodeId])

  const arrange = useCallback(() => {
    const nextPositions = positionFor(layers, null)
    setNodes(current => {
      const next = current.map(node => ({ ...node, position: nextPositions[node.id] ?? node.position }))
      savePositions(next)
      return next
    })
  }, [layers, savePositions, setNodes])

  useEffect(() => {
    if (arrangeSignal === lastArrangeSignal.current) return
    lastArrangeSignal.current = arrangeSignal
    arrange()
  }, [arrange, arrangeSignal])

  return { nodes, edges, cached, arrange, onEdgesChange, handleNodesChange, handleViewportChange }
}
