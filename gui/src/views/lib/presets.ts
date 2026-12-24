import type { PlanningTaskType } from '../../api/types'

export interface BuiltinPresetDisplay {
  name: string
  description: string
}

const BUILTIN_AGENT_PRESETS: Readonly<Record<string, BuiltinPresetDisplay>> = {
  builtin_general: {
    name: '通用助手',
    description: '用于深入调研问题、检索代码，并使用当前权限批准的工具执行多步任务。',
  },
  builtin_explore: {
    name: '项目探索',
    description: '只读调研助手，定位代码、配置与文档并输出可引用的证据，不修改工作区。',
  },
  builtin_review: {
    name: '代码审查',
    description: '独立只读审查助手，按完成标准核查结果、风险与缺口，不修改工作区。',
  },
}

const KNOWN_ENGLISH_PRESET_DESC_PREFIXES = [
  'General-purpose agent',
  'Read-only investigator',
  'Independent read-only verifier',
]

export function isBuiltinAgentPreset(definitionId: string): boolean {
  return Object.hasOwn(BUILTIN_AGENT_PRESETS, definitionId)
}

export function formatAgentPresetDisplay(preset: {
  definition_id: string
  name: string
  description: string
}): { title: string; description: string; isBuiltin: boolean } {
  if (!Object.hasOwn(BUILTIN_AGENT_PRESETS, preset.definition_id)) {
    return {
      title: preset.name,
      description: preset.description,
      isBuiltin: false,
    }
  }
  const meta = BUILTIN_AGENT_PRESETS[preset.definition_id]!
  const isEnglishServerCopy =
    !preset.description.trim() ||
    KNOWN_ENGLISH_PRESET_DESC_PREFIXES.some(prefix => preset.description.startsWith(prefix))
  return {
    title: meta.name,
    description: isEnglishServerCopy ? meta.description : preset.description,
    isBuiltin: true,
  }
}

const BUILTIN_WORKFLOWS: Readonly<Record<string, BuiltinPresetDisplay>> = {
  builtin_direct_workflow: {
    name: '直接执行',
    description: '在当前会话中通过工作流调度器直接运行单个任务。',
  },
  builtin_explore_implement_verify: {
    name: '探索、实现与验证',
    description: '包含探索、实现与验证三步的协作模板，可复制后按需调整步骤与连接。',
  },
}

const KNOWN_ENGLISH_WORKFLOW_DESC_PREFIXES = [
  'Run one task in the invoking Session',
  'Minimal editable multi-Agent suggestion',
]

export function formatWorkflowDisplay(workflow: {
  workflow_definition_id: string
  origin?: 'user' | 'builtin'
  source?: { name: string; description: string } | null
}): { name: string; description: string; isBuiltin: boolean } {
  const isBuiltin = workflow.origin === 'builtin'
  if (isBuiltin && Object.hasOwn(BUILTIN_WORKFLOWS, workflow.workflow_definition_id)) {
    const meta = BUILTIN_WORKFLOWS[workflow.workflow_definition_id]!
    const rawDesc = workflow.source?.description ?? ''
    const useLocalizedDesc =
      !rawDesc.trim() ||
      KNOWN_ENGLISH_WORKFLOW_DESC_PREFIXES.some(prefix => rawDesc.startsWith(prefix))
    return {
      name: meta.name,
      description: useLocalizedDesc ? meta.description : rawDesc,
      isBuiltin: true,
    }
  }
  return {
    name: workflow.source?.name ?? workflow.workflow_definition_id,
    description: workflow.source?.description ?? '',
    isBuiltin,
  }
}

export const PLANNING_TASK_TYPE_OPTIONS: ReadonlyArray<{
  value: PlanningTaskType
  label: string
}> = [
  { value: 'implementation', label: '功能实现' },
  { value: 'refactor', label: '重构' },
  { value: 'research', label: '调研' },
  { value: 'explanation', label: '解释' },
  { value: 'diagnosis', label: '诊断' },
  { value: 'general', label: '通用' },
]

export const PLANNING_TASK_TYPE_LABELS: Readonly<Record<string, string>> = {
  '*': '所有任务',
  implementation: '功能实现',
  refactor: '重构',
  research: '调研',
  explanation: '解释',
  diagnosis: '诊断',
  general: '通用',
}

export function planningTaskTypeLabel(taskType: string): string {
  return Object.hasOwn(PLANNING_TASK_TYPE_LABELS, taskType)
    ? PLANNING_TASK_TYPE_LABELS[taskType]!
    : taskType
}

export const ORCHESTRATION_SCOPE_LABELS: Readonly<Record<'workspace' | 'global', string>> = {
  workspace: '当前项目',
  global: '全局',
}

export const ORCHESTRATION_MULTI_AGENT_OPTIONS: ReadonlyArray<{
  value: 'true' | 'false'
  label: string
}> = [
  { value: 'true', label: '按任务建议' },
  { value: 'false', label: '优先直接执行' },
]

export const ORCHESTRATION_REVIEW_OPTIONS: ReadonlyArray<{
  value: 'adaptive' | 'required' | 'skip'
  label: string
}> = [
  { value: 'adaptive', label: '按风险与价值' },
  { value: 'required', label: '需要审查员' },
  { value: 'skip', label: '跳过审查员' },
]

export const ORCHESTRATION_AUTO_RUN_OPTIONS: ReadonlyArray<{
  value: 'approval_only' | 'auto'
  label: string
}> = [
  { value: 'approval_only', label: '每次确认' },
  { value: 'auto', label: '自动运行' },
]

export const ORCHESTRATION_REPLAN_OPTIONS: ReadonlyArray<{
  value: 'approval_only' | 'allow_low_risk'
  label: string
}> = [
  { value: 'approval_only', label: '每个提案均需批准' },
  { value: 'allow_low_risk', label: '允许低风险提案自动应用' },
]

const PLANNER_RISK_LABELS: Readonly<Record<string, string>> = {
  low: '低',
  medium: '中',
  high: '高',
}

export function plannerRiskLabel(risk: string): string {
  return Object.hasOwn(PLANNER_RISK_LABELS, risk) ? PLANNER_RISK_LABELS[risk]! : risk
}

const PLANNER_START_LABELS: Readonly<Record<string, string>> = {
  direct: '直接执行',
  grammar: '通用结构规划',
  explore_implement_verify: '探索、实现与验证',
}

export function plannerStartingPointLabel(start: string): string {
  return Object.hasOwn(PLANNER_START_LABELS, start) ? PLANNER_START_LABELS[start]! : start
}
