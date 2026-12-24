import type {
  AgentDefinitionViewWire,
  AgentNodeSourceWire,
  WorkflowDefinitionSourceWire,
  WorkflowDefinitionViewWire,
} from '../../api/types'
import { sourceFromRevision } from '../lib/editor'
import { layeredPositions } from '../lib/graph'
import { formatWorkflowDisplay } from '../lib/presets'

export const UNNAMED_STEP_TITLE = '未命名步骤'
export const UNNAMED_AGENT_TITLE = '未命名助手'
const DEFAULT_TITLE_LIMIT = 72

export interface StepDisplayModel {
  nodeId: string
  title: string
  fullTitle: string
  cardTitle: string
  duplicateTitle: boolean
  agentName: string
  agentAvailability: 'available' | 'revoked' | 'unpublished' | 'missing'
  versionId: string
  contentHash: string
}

function normalizedObjective(objective: string): string {
  return objective.replace(/\s+/gu, ' ').trim() || UNNAMED_STEP_TITLE
}

/** Pick the first non-empty semantic line without changing the stored objective. */
export function objectiveTitle(objective: string, limit = DEFAULT_TITLE_LIMIT): string {
  const line = objective
    .split(/\r?\n|\r/u)
    .map(value => value.replace(/\s+/gu, ' ').trim())
    .find(Boolean)
  return truncateDisplay(line ?? UNNAMED_STEP_TITLE, limit)
}

/** Truncate by Unicode code points so a surrogate pair is never split. */
export function truncateDisplay(value: string, limit = DEFAULT_TITLE_LIMIT): string {
  if (limit < 2) return Array.from(value).slice(0, Math.max(0, limit)).join('')
  const characters = Array.from(value)
  return characters.length >= limit
    ? `${characters.slice(0, limit - 1).join('')}…`
    : value
}

function agentFor(
  node: AgentNodeSourceWire,
  agents: readonly AgentDefinitionViewWire[],
): Pick<StepDisplayModel, 'agentName' | 'agentAvailability'> {
  const definition = agents.find(item => item.definition_id === node.agent_definition_ref.definition_id)
  if (definition === undefined) {
    return { agentName: UNNAMED_AGENT_TITLE, agentAvailability: 'missing' }
  }
  const name = definition.source?.name ?? definition.published_version?.source.name ?? UNNAMED_AGENT_TITLE
  if (definition.revoked) return { agentName: name, agentAvailability: 'revoked' }
  if (definition.published_version === null) return { agentName: name, agentAvailability: 'unpublished' }
  return { agentName: name, agentAvailability: 'available' }
}

/**
 * Use the objective as the title and disambiguate duplicates by node ID.
 */
export function buildStepDisplayModels(
  source: WorkflowDefinitionSourceWire,
  agents: readonly AgentDefinitionViewWire[],
  limit = DEFAULT_TITLE_LIMIT,
): StepDisplayModel[] {
  const rows = source.nodes.map(node => {
    const fullTitle = normalizedObjective(node.task_contract.objective)
    const title = objectiveTitle(node.task_contract.objective, limit)
    return {
      node,
      title,
      fullTitle,
      ...agentFor(node, agents),
    }
  })
  const counts = new Map<string, number>()
  for (const row of rows) counts.set(row.title, (counts.get(row.title) ?? 0) + 1)
  return rows.map(row => ({
    nodeId: row.node.node_id,
    title: row.title,
    fullTitle: row.fullTitle,
    cardTitle: counts.get(row.title)! > 1 ? `${row.title} · ${row.node.node_id}` : row.title,
    duplicateTitle: counts.get(row.title)! > 1,
    agentName: row.agentName,
    agentAvailability: row.agentAvailability,
    versionId: row.node.agent_definition_ref.version_id,
    contentHash: row.node.agent_definition_ref.content_hash,
  }))
}

export interface ReadOnlyTemplateStep {
  step: StepDisplayModel
  accessMode: 'read' | 'write'
  predecessors: Array<{ nodeId: string; title: string; missing: boolean }>
  layer: number
  parallelCount: number
  hasCycle: boolean
}

function dependencyOrderedNodes(source: WorkflowDefinitionSourceWire) {
  const positions = layeredPositions(
    source.nodes.map(node => node.node_id),
    source.edges,
  )
  const hasCycle = source.edges.some(edge => {
    const from = positions.get(edge.from_node_id)
    const to = positions.get(edge.to_node_id)
    return from !== undefined && to !== undefined && from.layer >= to.layer
  })
  const layerCounts = new Map<number, number>()
  for (const pos of positions.values()) {
    layerCounts.set(pos.layer, (layerCounts.get(pos.layer) ?? 0) + 1)
  }
  const ordered = source.nodes
    .map((node, index) => ({
      node,
      index,
      pos: positions.get(node.node_id) ?? { layer: 0, row: index },
    }))
    .sort((a, b) =>
      (a.pos.layer - b.pos.layer) ||
      (a.pos.row - b.pos.row) ||
      (a.index - b.index),
    )
  return { ordered, hasCycle, layerCounts }
}

/**
 * Order template steps by dependency using stable topological layering for
 * read-only preview. Never mutates source and preserves every node on cycles
 * or dangling edges, mapping access mode strictly by node_id.
 */
export function buildReadOnlyTemplateSteps(
  source: WorkflowDefinitionSourceWire,
  agents: readonly AgentDefinitionViewWire[],
): ReadOnlyTemplateStep[] {
  const models = buildStepDisplayModels(source, agents)
  const modelById = new Map(models.map(model => [model.nodeId, model]))
  const { ordered, hasCycle, layerCounts } = dependencyOrderedNodes(source)

  return ordered.map(({ node, index, pos }) => {
    const step = models[index]!
    const seenPreds = new Set<string>()
    const predecessors: Array<{ nodeId: string; title: string; missing: boolean }> = []
    for (const edge of source.edges) {
      if (edge.to_node_id !== node.node_id || seenPreds.has(edge.from_node_id)) continue
      seenPreds.add(edge.from_node_id)
      const upstream = modelById.get(edge.from_node_id)
      predecessors.push({
        nodeId: edge.from_node_id,
        title: upstream?.title ?? edge.from_node_id,
        missing: upstream === undefined,
      })
    }
    return {
      step,
      accessMode: node.access_mode,
      predecessors,
      layer: pos.layer,
      parallelCount: layerCounts.get(pos.layer) ?? 1,
      hasCycle,
    }
  })
}

export interface WorkflowTemplateSummary {
  name: string
  purpose: string
  isBuiltin: boolean
  isReadOnly: boolean
  stepCount: number | null
  capabilityLabel: string
  missingConditions: string[]
  source: WorkflowDefinitionSourceWire | null
}

export function summarizeWorkflowTemplate(
  workflow: WorkflowDefinitionViewWire,
  agents: readonly AgentDefinitionViewWire[],
  agentsLoaded = true,
): WorkflowTemplateSummary {
  const display = formatWorkflowDisplay(workflow)
  const source = workflow.published_revision
    ? sourceFromRevision(workflow.published_revision) ?? workflow.source
    : workflow.source
  const isReadOnly = workflow.origin === 'builtin' || workflow.revoked
  const missing: string[] = []

  if (workflow.revoked) missing.push('该模板已撤销')
  if (workflow.head !== null && !workflow.head.enabled) missing.push('该模板当前已停用')
  if (source === null) {
    missing.push('缺少模板步骤配置')
    return {
      name: display.name,
      purpose: display.description || '暂无用途说明。',
      isBuiltin: display.isBuiltin,
      isReadOnly,
      stepCount: null,
      capabilityLabel: '未知（缺少步骤配置）',
      missingConditions: missing,
      source: null,
    }
  }

  const writeCount = source.nodes.filter(node => node.access_mode === 'write').length
  const capabilityLabel = writeCount === 0
    ? '仅只读'
    : `可写入（${writeCount}/${source.nodes.length} 步）`

  if (agentsLoaded) {
    const agentIssues = new Map<string, string[]>()
    const addAgentIssue = (reason: string, label: string) => {
      const names = agentIssues.get(reason)
      if (names === undefined) {
        agentIssues.set(reason, [label])
      } else if (!names.includes(label)) {
        names.push(label)
      }
    }
    for (const { node } of dependencyOrderedNodes(source).ordered) {
      const agent = agents.find(item => item.definition_id === node.agent_definition_ref.definition_id)
      const label = agent?.source?.name ?? agent?.published_version?.source.name ?? node.agent_definition_ref.definition_id
      if (agent === undefined) {
        addAgentIssue('缺少助手', label)
      } else if (agent.revoked) {
        addAgentIssue('助手已撤销', label)
      } else if (agent.published_version === null) {
        addAgentIssue('助手未发布可用版本', label)
      } else if (node.access_mode === 'write' && agent.published_version.source.access_mode_ceiling === 'read') {
        addAgentIssue('步骤权限超出助手上限', label)
      }
    }
    for (const [reason, names] of agentIssues) {
      missing.push(`${reason}：${names.join('、')}`)
    }
  }

  return {
    name: display.name,
    purpose: display.description || '暂无用途说明。',
    isBuiltin: display.isBuiltin,
    isReadOnly,
    stepCount: source.nodes.length,
    capabilityLabel,
    missingConditions: [...new Set(missing)],
    source,
  }
}
