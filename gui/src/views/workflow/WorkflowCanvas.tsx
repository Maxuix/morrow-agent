import { useCallback, useEffect, useMemo, useRef, type ComponentProps } from 'react'
import {
  Background, Controls, MarkerType, ReactFlow, useStoreApi,
  type Connection, type Edge, type Node,
} from '@xyflow/react'
import '@xyflow/react/dist/base.css'
import type { PositionedNode } from '../lib/graph'
import { canvasNodeTypes, SelectedNodeContext, type MorrowFlowNode } from './CanvasNodes'
import { useDefinitionCanvas, type DefinitionCanvasModelProps } from './useDefinitionCanvas'

interface CanvasEdgeRef {
  id: string
  source: string
  target: string
}

/**
 * Edge rendering needs measured handle bounds. Whenever the caller passes a
 * fresh node-object identity (e.g. after a server refresh), React Flow
 * re-initializes the nodes and measurement only resumes via ResizeObserver,
 * which can be starved (occluded windows, mid-generation mounts) and then
 * silently drops edges. A synchronous internals update per node-identity
 * change keeps edges deterministic without relying on animation frames.
 */
function NodeInternalsSync({ nodes }: { nodes: PositionedNode[] }) {
  const store = useStoreApi()
  const nodesRef = useRef(nodes)
  nodesRef.current = nodes
  useEffect(() => {
    const sync = () => {
      const { domNode, updateNodeInternals } = store.getState()
      const updates = new Map<string, { id: string; nodeElement: HTMLDivElement; force: true }>()
      for (const { id } of nodesRef.current) {
        const nodeElement = domNode?.querySelector<HTMLDivElement>(`.react-flow__node[data-id="${id}"]`)
        if (nodeElement) updates.set(id, { id, nodeElement, force: true })
      }
      if (updates.size > 0) updateNodeInternals(updates)
    }
    sync()
    const timer = setTimeout(sync, 150)
    return () => clearTimeout(timer)
  }, [nodes, store])
  return null
}

/**
 * Read-only by default; the canvas never fetches anything. Passing
 * `onConnectEdge` makes handles connectable (graph-driven dependency edits);
 * passing `onSelectEdge` enables edge selection for removal. Node positions
 * come pre-computed from the layered layout and are not draggable, so the
 * layout stays a pure function of the topology. `nodes` identity must stay
 * stable across unrelated re-renders (React Flow re-initializes measurement
 * for fresh node objects, which silently drops edges).
 */
function RunPlanCanvas({
  nodes,
  edges,
  onSelectNode,
  selectedNodeId,
  selectedEdgeId = null,
  onSelectEdge,
  onConnectEdge,
  fullscreen = false,
  ariaLabel = '流程图',
}: {
  nodes: PositionedNode[]
  edges: CanvasEdgeRef[]
  onSelectNode: (nodeId: string) => void
  selectedNodeId?: string | null
  selectedEdgeId?: string | null
  onSelectEdge?: (edgeId: string | null) => void
  /** Presence unlocks handle-to-handle dependency drawing (source → target). */
  onConnectEdge?: (source: string, target: string) => void
  fullscreen?: boolean
  ariaLabel?: string
}) {
  const flowNodes = useMemo<MorrowFlowNode[]>(
    () =>
      nodes.map((node) => ({
        id: node.id,
        type: 'morrowNode',
        position: { x: node.x, y: node.y },
        data: node.data,
      })),
    [nodes],
  )
  const flowEdges = useMemo<Edge[]>(
    () =>
      edges.map((edge) => ({
        ...edge,
        selected: edge.id === selectedEdgeId,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color: edge.id === selectedEdgeId ? 'var(--accent)' : 'var(--border-subtle)',
          width: 16,
          height: 16,
        },
        style: {
          stroke: edge.id === selectedEdgeId ? 'var(--accent)' : 'var(--border-subtle)',
          strokeWidth: edge.id === selectedEdgeId ? 2 : 1.5,
        },
      })),
    [edges, selectedEdgeId],
  )

  const handleConnect = onConnectEdge
    ? (connection: Connection) => {
        if (connection.source && connection.target) onConnectEdge(connection.source, connection.target)
      }
    : undefined
  const onSelectNodeRef = useRef(onSelectNode)
  onSelectNodeRef.current = onSelectNode
  const prevRfSelectedRef = useRef<string | null>(null)
  const pendingClickRef = useRef<string | null>(null)

  const handleNodeClick = useCallback((_: unknown, node: MorrowFlowNode) => {
    if (node.id !== prevRfSelectedRef.current) {
      pendingClickRef.current = node.id
    }
    onSelectNodeRef.current(node.id)
  }, [])

  const handleSelectionChange = useCallback(({ nodes: selected }: { nodes: Node[] }) => {
    const first = selected[0]?.id ?? null
    if (first === prevRfSelectedRef.current) return
    prevRfSelectedRef.current = first
    if (pendingClickRef.current !== null) {
      if (first === pendingClickRef.current) {
        pendingClickRef.current = null
      }
      return
    }
    if (first !== null) onSelectNodeRef.current(first)
  }, [])

  return (
    <div
      className={`rounded-[10px] border border-subtle bg-base ${fullscreen ? 'h-full w-full' : 'h-80'}`}
      data-testid="workflow-graph-canvas"
      aria-label={ariaLabel}
    >
      <FlowSurface
        selectedNodeId={selectedNodeId}
        onSelectEdge={onSelectEdge}
        nodes={flowNodes}
        edges={flowEdges}
        nodesDraggable={false}
        nodesConnectable={onConnectEdge !== undefined}
        controlsPosition="bottom-right"
        minZoom={0.3}
        maxZoom={1.5}
        onNodeClick={handleNodeClick}
        onConnect={handleConnect}
        onPaneClick={onSelectEdge ? () => onSelectEdge(null) : undefined}
        onSelectionChange={handleSelectionChange}
      >
        <NodeInternalsSync nodes={nodes} />
      </FlowSurface>
    </div>
  )
}

type DefinitionCanvasProps = DefinitionCanvasModelProps & {
  onSelectEdge: (edgeId: string) => void
  onConnect: (connection: Connection) => void
  onReconnect: (edge: Edge, connection: Connection) => void
  onDeleteEdges: (edges: Edge[]) => void
}

function DefinitionCanvas({ onSelectEdge, onConnect, onReconnect, onDeleteEdges, ...props }: DefinitionCanvasProps) {
  const { source, disabled, selectedNodeId } = props
  const { nodes, edges, cached, arrange, onEdgesChange, handleNodesChange, handleViewportChange } = useDefinitionCanvas(props)
  return (
    <section className="workflow-canvas-panel" aria-label="流程画布">
      <div className="workflow-canvas-heading">
        <h2>流程画布</h2>
        <button type="button" className="editor-button" disabled={disabled || source.nodes.length === 0} onClick={arrange}>整理布局</button>
      </div>
      <div className="workflow-canvas-surface">
        {source.nodes.length === 0 ? (
          <div className="workflow-empty-canvas"><strong>还没有步骤</strong><span>点击左上角「添加步骤」开始编排。</span></div>
        ) : (
          <FlowSurface
            selectedNodeId={selectedNodeId}
            onSelectEdge={onSelectEdge}
            nodes={nodes}
            edges={edges}
            onNodesChange={handleNodesChange}
            onEdgesChange={onEdgesChange}
            onConnect={onConnect}
            onReconnect={onReconnect}
            onEdgesDelete={onDeleteEdges}
            onMoveEnd={(_, viewport) => handleViewportChange(viewport)}
            nodesConnectable={!disabled}
            nodesFocusable={false}
            edgesReconnectable={!disabled}
            defaultViewport={cached?.viewport ?? undefined}
          />
        )}
      </div>
    </section>
  )
}

type CanvasProps =
  | ({mode: 'run' | 'plan'} & ComponentProps<typeof RunPlanCanvas>)
  | ({mode: 'definition'} & ComponentProps<typeof DefinitionCanvas>)

export function WorkflowCanvas(props: CanvasProps) {
  return props.mode === 'definition' ? <DefinitionCanvas {...props} /> : <RunPlanCanvas {...props} />
}

function FlowSurface<FlowNode extends Node>({
  selectedNodeId, onSelectEdge, controlsPosition, defaultViewport, children, ...props
}: ComponentProps<typeof ReactFlow<FlowNode>> & {
  selectedNodeId?: string | null
  onSelectEdge?: (edgeId: string) => void
  controlsPosition?: 'bottom-right'
}) {
  return (
    <SelectedNodeContext.Provider value={selectedNodeId}>
      <ReactFlow<FlowNode>
        nodeTypes={canvasNodeTypes}
        deleteKeyCode={null}
        defaultViewport={defaultViewport}
        fitView={!defaultViewport}
        onEdgeClick={onSelectEdge ? (_, edge) => onSelectEdge(edge.id) : undefined}
        {...props}
      >
        <Background color="var(--border-subtle)" gap={16} />
        <Controls showInteractive={false} position={controlsPosition} />
        {children}
      </ReactFlow>
    </SelectedNodeContext.Provider>
  )
}
