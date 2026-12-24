import type {
  PlanningOperationWire,
  TaskPlanViewWire,
  WorkflowDefinitionSourceWire,
  WorkflowStatus,
} from '../../api/types'

/**
 * Server-derived phases for the Chat task-plan panel. Every phase maps to a
 * text label — state is never conveyed by color alone.
 */
export type TaskPlanPhase =
  | 'idle'
  | 'generating'
  | 'needs_input'
  | 'select_plan'
  | 'invalid'
  | 'ready'
  | 'error'
  | 'running'
  | 'pausing'
  | 'paused'
  | 'completed'

const RUN_TERMINAL: ReadonlySet<WorkflowStatus> = new Set([
  'completed',
  'failed',
  'cancelled',
  'superseded',
])

export function runIsTerminal(status: WorkflowStatus): boolean {
  return RUN_TERMINAL.has(status)
}

/** The server returns the latest page in insertion order. */
export function latestOperation(view: TaskPlanViewWire): PlanningOperationWire | null {
  return view.operations.at(-1) ?? null
}

/** Phase derived exclusively from the current server control projection. */
const CONTROL_PHASE: Record<TaskPlanViewWire['control']['state'], TaskPlanPhase> = {
  none: 'idle',
  draft: 'ready',
  generating: 'generating',
  // A terminal generation left no draft: the failure must surface as an
  // error, never as a perpetual "generating" state.
  generate_failed: 'error',
  running: 'running',
  draining: 'pausing',
  paused: 'paused',
  repair_ready: 'ready',
  repair_draft: 'needs_input',
  terminal: 'completed',
}

export function taskPlanPhase(view: TaskPlanViewWire | null): TaskPlanPhase {
  if (view === null) return 'idle'
  if (view.binding === null) return view.draft_options?.length ? 'select_plan' : 'idle'
  const phase = CONTROL_PHASE[view.control.state]
  if (phase === 'ready') {
    // A draft that is present but not admissible is needs_input/invalid.
    if (view.draft !== null && view.draft.draft.status === 'invalid') return 'invalid'
    if (!view.execution.allowed) return 'needs_input'
  }
  return phase
}

const PHASE_LABELS: Record<TaskPlanPhase, string> = {
  idle: '未生成计划',
  generating: '正在生成计划…',
  needs_input: '计划需补充后才能开始',
  select_plan: '选择要查看的计划',
  invalid: '计划无效，需修复',
  ready: '计划就绪',
  error: '生成失败',
  running: '计划执行中',
  pausing: '正在暂停…',
  paused: '已暂停，可继续',
  completed: '计划已结束',
}

export function taskPlanPhaseLabel(phase: TaskPlanPhase): string {
  return PHASE_LABELS[phase]
}

/** Matches Core `range(3)` / `attempt BETWEEN 0 AND 2` on planning requests. */
export const PLANNING_ATTEMPT_LIMIT = 3

/** In-flight planning copy; attempt counts come from the server projection.
 *  No wall-clock stopwatch: live elapsed text is never shown (D14). */
export function planningProgressText(operation: PlanningOperationWire): string {
  const recorded = operation.usage?.attempts ?? 0
  const current = Math.min(Math.max(recorded, 1), PLANNING_ATTEMPT_LIMIT)
  return `正在生成计划 · ${current}/${PLANNING_ATTEMPT_LIMIT}`
}

/** Sanitized provider failure codes → display reason; unknown codes stay generic. */
const PROVIDER_REASON_LABELS: Record<string, string> = {
  auth: '凭据被拒绝',
  network: '网络不可达',
  rate_limit: '请求被限流',
  timeout: '等待超时',
  invalid_response: '响应无效',
  context_overflow: '任务上下文超限',
  internal: '服务端内部错误',
  credential_missing: '未配置凭据',
}

/** Stable user-facing text for planning diagnostics; unknown codes stay as-is. */
export function planningDiagnosticText(diagnostics: string[]): string {
  return diagnostics
    .map((item) => {
      if (item.startsWith('invalid_plan')) {
        return '计划校验失败，请修改任务描述后重试。'
      }
      if (item.includes('planning_provider_unavailable')) {
        const detail = /(?:^|:)planning_provider_unavailable(?::([\w-]+))?/.exec(item)?.[1]
        const reason = detail ? PROVIDER_REASON_LABELS[detail] : undefined
        return `规划模型暂时不可用${reason ? `（${reason}）` : ''}。请稍后重试。`
      }
      return item
    })
    .join('；')
}

export function taskPlanStatusHint(
  phase: TaskPlanPhase,
  view: TaskPlanViewWire | null,
  operation: PlanningOperationWire | null,
): string {
  if (phase === 'generating' && operation !== null && view?.binding) return planningProgressText(operation)
  return ''
}

/** Human-readable blockers from `AdmissionPreview.blockers`. */
export function blockerText(blockers: string[]): string {
  return blockers
    .map((code) =>
      code === 'invalid_draft'
        ? '当前草稿未通过完整校验'
        : code === 'execution_selection_incompatible'
          ? '模型或工具与可用执行设置不兼容，请调整后重试'
          : code === 'plan_missing'
            ? '尚无当前计划草稿'
            : code === 'generation_in_flight'
              ? '请等待当前计划生成完成'
              : code,
    )
    .join('；')
}

/**
 * Stable retry identity for a planning submission: the same objective, base
 * version and operation reuse one command ID so a lost response can be
 * reconciled without duplicating work (Core replays the receipt).
 */
export function planningRequestKey(
  operation: 'generate' | 'revise',
  objective: string,
  baseDraftVersion: number,
): string {
  return JSON.stringify({ operation, objective, baseDraftVersion })
}

/**
 * `/workflow <目标>` and `/plan <目标>` keep the parameter text as the task
 * objective; the bare command keeps the existing input. Anything quoted,
 * inside code blocks or under a path never reaches this parser because the
 * command must be the first token of the message.
 */
export function workflowTarget(fullText: string): string {
  const trimmed = fullText.trim()
  const match = /^\/(?:workflow|plan)\b\s*/.exec(trimmed)
  return match === null ? '' : trimmed.slice(match[0].length).trim()
}

/** Dependency parents of one node from the draft source edges. */
export function nodeParents(source: WorkflowDefinitionSourceWire, nodeId: string): string[] {
  return source.edges
    .filter((edge) => edge.to_node_id === nodeId)
    .map((edge) => edge.from_node_id)
}

/**
 * The explicit start stays disabled with unsaved edits, a lost connection or
 * any non-ready phase — text next to the button names the blocking reason.
 */
export function canStartPlan(options: {
  phase: TaskPlanPhase
  busy: boolean
  unsaved: boolean
  connected: boolean
}): boolean {
  return options.phase === 'ready' && !options.busy && !options.unsaved && options.connected
}

/** `preset:x` / `custom:id` → display label. */
export function agentSelectionLabel(agent: string): string {
  if (agent === 'preset:general') return 'General · 通用执行'
  if (agent === 'preset:explore') return 'Explore · 只读探查'
  if (agent === 'preset:review') return 'Review · 只读审查'
  if (agent.startsWith('custom:')) return `自定义 ${agent.slice('custom:'.length)}`
  return agent
}

/**
 * Scenario rule for which surface leads the panel: while a run exists and no
 * modification candidate / change-mode draft is open, the frozen run topology
 * is the default view (executing, paused-without-candidate, or finished
 * history). Any current draft — initial, change, or repair — leads instead as
 * the editable review. The user can toggle while both exist.
 */
export function planRunTopologyDefault(view: TaskPlanViewWire | null): boolean {
  if (view === null || view.run === null) return false
  if (view.draft !== null && view.execution?.binding_started === false) return false
  if (view.binding?.mode === 'change' || view.binding?.mode === 'repair') return false
  if (view.candidate !== null) return false
  return true
}

/** Model resolution provenance → display label. */
export function modelSourceLabel(source: string): string {
  if (source === 'session') return '会话'
  if (source === 'agent') return 'Agent 设置'
  if (source === 'adapter_default') return '适配器默认'
  return source
}

export const RESPONSIBILITY_LABELS: Record<string, string> = {
  implementation: '实现',
  research: '调研',
  review: '审查',
  synthesis: '汇总',
  general: '通用',
}

export function runHasChangeDraft(view: TaskPlanViewWire | null, runId: string) {
  return view?.binding?.status === 'active' && view.binding.parent_run_id === runId &&
    view.binding.mode === 'change'
}
