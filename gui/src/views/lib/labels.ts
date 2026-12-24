/**
 * Status / enum → display label and dot styling. Pure and deterministic.
 *
 * UI copy follows the CLI's Chinese localization (审批/会话/工作流); technical
 * terms (run, node, revision id) stay in English. Color is never the only
 * signal: every status is rendered as dot + text label.
 */
import type {
  ApprovalDecisionWire,
  ApprovalWire,
  TaskRunStatus,
  WorkflowRunWire,
  WorkflowStatus,
} from '../../api/types'
import type { ConnectionState } from '../../state/sync'
import type { NodeDisplayStatus } from './graph'

export const WORKFLOW_STATUS_LABELS: Record<WorkflowStatus, string> = {
  queued: '排队中',
  running: '运行中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
  blocked: '受阻',
  draining: '正在暂停',
  paused: '已暂停',
  superseded: '已被新计划接管',
}

export function workflowStatusLabel(status: string): string {
  return WORKFLOW_STATUS_LABELS[status as WorkflowStatus] ?? '状态待确认'
}

export const INTERACTION_STATUS_LABELS: Record<string, string> = {
  queued: '等待处理', consumed: '已接纳', withdrawn: '已撤回', blocked: '受阻', settled: '已处理',
}

/** Per-node execution projection labels (BUG-GUI-002, P02). */
export const NODE_EXECUTION_LABELS: Record<
  'running' | 'pausing' | 'paused' | 'resuming' | 'needs_recovery',
  string
> = {
  running: '执行中',
  pausing: '正在暂停',
  resuming: '等待续跑',
  paused: '已暂停',
  needs_recovery: '待恢复',
}

/** Display label for run statuses plus the plan-review "尚未执行" marker. */
export function displayStatusLabel(status: NodeDisplayStatus): string {
  if (status === 'inherited') return '已继承'
  return status === 'planned' ? '尚未执行' : WORKFLOW_STATUS_LABELS[status]
}

/**
 * Tailwind classes for the status dot. `queued` and the plan-review marker
 * `planned` are outline-only per the design language; draining/paused share
 * the warm gray; cancelled and superseded use the muted outline treatment.
 */
export function statusDotClass(status: NodeDisplayStatus): string {
  switch (status) {
    case 'running':
      return 'bg-running'
    case 'inherited':
    case 'completed':
      return 'bg-completed'
    case 'failed':
      return 'bg-failed'
    case 'blocked':
      return 'bg-blocked'
    case 'draining':
    case 'paused':
    case 'cancelled':
      return 'bg-paused'
    case 'queued':
    case 'superseded':
    case 'planned':
      return 'border-2 border-queued'
  }
}

export const TASK_STATUS_LABELS: Record<TaskRunStatus, string> = {
  open: '进行中',
  ready_for_acceptance: '待验收',
  accepted: '已验收',
  cancelled: '已取消',
  failed: '失败',
  abandoned: '已放弃',
}

export function taskStatusLabel(status: string): string {
  return Object.hasOwn(TASK_STATUS_LABELS, status)
    ? TASK_STATUS_LABELS[status as TaskRunStatus] : '状态待确认'
}

const AGENT_STOP_LABELS: Readonly<Record<string, string>> = {
  provider_auth: '模型服务认证失败',
  provider_network: '模型服务网络连接失败',
  provider_rate_limit: '模型服务请求过于频繁',
  provider_timeout: '模型服务请求超时',
  invalid_response: '模型请求未返回有效结果',
  provider_tool_replay: '模型无法续接先前的工具请求',
  model_output_limit: '已达到输出或结果保存上限',
  content_filtered: '内容被模型服务过滤',
  context_budget: '上下文超过预算',
  model_call_limit: '已达到模型调用次数上限',
  tool_call_limit: '已达到工具调用次数上限',
  run_timeout: '运行超时',
  loop_detected: '检测到重复执行',
  missing_required_change: '缺少必需的变更',
  validation_missing: '尚未执行验证',
  validation_failed: '验证失败',
  unexpected_workspace_change: '检测到意外的工作区变更',
  forbidden_workspace_change: '检测到禁止的工作区变更',
  unresolved_tool: '工具请求未能处理',
  known_failure: '执行失败',
  verifier_failed: '验收检查失败',
  completion_inconclusive: '无法确认是否完成',
  internal: '执行遇到内部错误',
  user_pause: '此执行段已在安全点暂停',
  process_interrupted: '运行进程中断',
}

const PAUSE_REASONS: Record<string, string> = {
  user_interrupt: '用户请求中断',
  node_boundary: '在节点边界暂停',
  provider_failure: '模型服务请求失败',
  process_interrupt: '运行进程中断',
}

export function pauseReasonLabel(reason: string) {
  return Object.hasOwn(PAUSE_REASONS, reason) ? PAUSE_REASONS[reason] : '执行段原因待确认'
}

export function agentStopLabel(code: string): string {
  return Object.hasOwn(AGENT_STOP_LABELS, code) ? AGENT_STOP_LABELS[code] : '执行已停止，原因待确认'
}

export const OUTPUT_LIMIT_CAUSE_LABELS = {
  provider_length: '模型服务截断回复',
  message_storage_limit: '单条消息存储上限',
  tool_cycle_result_budget: '工具结果预算不足',
}

export const RUN_RELATION_LABELS: Record<WorkflowRunWire['run_relation'], string> = {
  initial: '初始',
  continuation: '延续',
  rerun: '重跑',
}

export const RISK_LEVEL_LABELS: Record<ApprovalWire['risk_level'], string> = {
  low: '低风险',
  medium: '中风险',
  high: '高风险',
}

/**
 * Patch risk reason codes (§6.3 C8 dimensions) → Chinese labels. Unknown codes
 * are rendered as-is (font-mono) by the caller.
 */
export const RISK_REASON_LABELS: Record<string, string> = {
  node_removed: '删除用户声明的节点',
  review_or_test_gate_removed: '移除审查或测试门禁',
  output_contract_relaxed: '放宽输出合同',
  report_dependency_removed: '删除测试/报告依赖',
  input_dependency_removed: '移除或替换节点输入证据',
  control_edge_removed: '删除控制边',
  writer_order_changed: '改变写入节点顺序',
  required_outputs_retargeted: '改变结果输出指向',
  task_objective_changed: '改变写入步骤的任务目标',
  conversation_scope_changed: '改变会话隔离',
  provider_model_boundary_changed: '更改模型服务或模型',
  cap_or_deadline_relaxed: '放宽或移除上限/期限',
  permission_widened: '扩大权限',
  role_replaced: '替换角色',
}

export const APPROVAL_DECISION_LABELS: Record<ApprovalDecisionWire, string> = {
  allow_once: '允许本次执行',
  deny: '拒绝',
  allow_session: '本会话同范围免批',
}

export const CONNECTION_LABELS: Record<ConnectionState, string> = {
  connecting: '正在连接…',
  live: '本地服务已连接',
  reconnecting: '连接中断，正在重连…',
  offline: '已离线',
  unauthorized: '会话令牌无效',
}

/** Compact id for display: keeps the type prefix, truncates the body. */
export function shortId(id: string): string {
  const separator = id.indexOf('_')
  if (separator < 0) return id.length <= 10 ? id : `${id.slice(0, 10)}…`
  const body = id.slice(separator + 1)
  return body.length <= 6 ? id : `${id.slice(0, separator + 1)}${body.slice(0, 6)}…`
}

/** ISO timestamp → `MM-DD HH:MM:SS` local time; returns the raw string if unparseable. */
export function formatTimestamp(iso: string | null): string {
  if (iso === null) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (value: number) => String(value).padStart(2, '0')
  return (
    `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  )
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`
}
