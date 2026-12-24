import type { ExecutionItem, ExecutionView } from '../../api/chat'
import type { GuiPauseRequest } from '../../api/contracts'
import type { NodeExecutionWire } from '../../api/types'
import type { NodeDisplayStatus } from './graph'
import { displayStatusLabel, NODE_EXECUTION_LABELS } from './labels'
import { chatPath } from '../../api/chat'

/**
 * Shared execution-state selection for the Chat surface. Header, composer,
 * session actions and stop routing all read these helpers so run state and
 * input capability can never diverge between surfaces.
 *
 * The projection is advisory: every routed control is still validated by its
 * own endpoint against durable facts.
 */

export function executionBusy(execution: ExecutionItem | null | undefined): boolean {
  return !!execution && execution.state !== 'idle'
}

/** True while the user's stop intent is recorded but not yet settled. */
export function executionStopping(execution: ExecutionItem | null | undefined): boolean {
  return execution?.state === 'stopping'
}

export function workflowPhaseLabel(status: string | null | undefined, providerInterrupted = false): string | null {
  if (status === 'draining' || status === 'pausing') return '正在暂停…'
  if (status === 'paused') return providerInterrupted ? '模型请求中断，工作流待恢复' : '已暂停，可继续'
  if (status === 'needs_recovery' || status === 'blocked') return '工作流待恢复'
  if (status === 'stopping') return '正在取消工作流…'
  if (status === 'cancelled') return '工作流已取消'
  return null
}

/** Header/status text for the current execution, or null when idle. */
export function executionLabel(execution: ExecutionView | null | undefined): string | null {
  if (!executionBusy(execution) || execution === null || execution === undefined) return null
  if (execution.owner === 'workflow') {
    const phase = workflowPhaseLabel(execution.state)
    if (phase) return phase
  }
  if (execution.state === 'needs_recovery') return '执行待恢复'
  if (execution.state === 'waiting_for_provider') return '工作流等待 Provider 配置'
  if (execution.state === 'waiting_approval') return '等待工具审批'
  if (execution.state === 'stopping') return '正在停止…'
  if (execution.state === 'pausing') return '正在暂停…'
  if (execution.state === 'paused') return '已暂停'
  if (execution.state === 'queued') return '排队中'
  const who =
    execution.owner === 'workflow'
      ? '工作流执行中'
      : execution.owner === 'planning'
        ? '正在生成计划'
        : '正在运行'
  return who + (execution.node_run_ids.length > 1 ? ` · ${execution.node_run_ids.length} 个并行节点` : '')
}

export type ExecutionStopTarget =
  | { kind: 'chat' }
  | { kind: 'workflow'; workflowRunId: string }
  | { kind: 'planning'; operationId: string }

/**
 * Where the composer stop button must route for the current primary
 * execution: ordinary chat keeps its queue stop, Workflow runs go through
 * the run cancel endpoint, plan generation cancels its operation. Null when
 * nothing is running or the backend advertises no stop action.
 */
export function executionStopTarget(
  execution: ExecutionItem | null | undefined,
): ExecutionStopTarget | null {
  return executionControlTarget(execution, 'stop')
}

/**
 * Whether the composer should accept ordinary input. Isolated workflow node
 * sessions are execution detail; the backend rejects submissions regardless.
 */
export function executionAcceptsInput(execution: ExecutionView | null | undefined): boolean {
  if (!execution) return true
  return execution.accepts_chat_input !== false
}

/** Pick the execution of one owner from the projection, if present. */
export function executionOfOwner(
  execution: ExecutionView | null | undefined,
  owner: ExecutionItem['owner'],
): ExecutionItem | null {
  if (!execution) return null
  if (execution.owner === owner) return execution
  return execution.executions.find((item) => item.owner === owner) ?? null
}

// ---------------------------------------------------------------------------
// P09.1: unified pause/continue derivation (D01). The composer's primary
// control and its independent secondary cancel both derive from ONE
// execution/control snapshot: the server-projected `state` plus
// `allowed_actions`. The client never invents an action the projection did
// not offer, and cancel is never folded into pause/resume.
// ---------------------------------------------------------------------------

export type ExecutionControlKind = 'pause' | 'resume'

export interface ExecutionPrimaryControl {
  kind: ExecutionControlKind
  scope: 'run'
  /** Visible label; settling states announce the pending transition. */
  label: string
  /** Intent accepted but not settled; the button waits, disabled. */
  settling: boolean
}

export interface ExecutionControlView {
  primary: ExecutionPrimaryControl | null
  /** Independent secondary cancel; separate from pause/resume (D01). */
  cancel: { available: boolean; settling: boolean }
}

const IDLE_CONTROLS: ExecutionControlView = {
  primary: null,
  cancel: { available: false, settling: false },
}

export function executionControls(
  execution: ExecutionItem | null | undefined,
): ExecutionControlView {
  if (!execution || execution.state === 'idle') return IDLE_CONTROLS
  const allowed = new Set(execution.allowed_actions)
  let primary: ExecutionPrimaryControl | null = null
  if (execution.owner === 'planning' || execution.state === 'stopping') {
    primary = null
  } else if (execution.state === 'pausing' && !allowed.has('resume')) {
    primary = {kind: 'pause', scope: 'run', label: '正在暂停…', settling: true}
  } else if (execution.state === 'paused' || execution.state === 'pausing') {
    primary = allowed.has('resume')
      ? {
          kind: 'resume',
          scope: 'run',
          label: execution.owner === 'workflow' ? '继续执行' : '继续',
          settling: false,
        }
      : null
  } else {
    primary = allowed.has('pause')
      ? {
          kind: 'pause',
          scope: 'run',
          label: execution.owner === 'workflow' ? '暂停工作流' : '暂停',
          settling: false,
        }
      : null
  }
  return {
    primary,
    cancel: {
      available: allowed.has('stop') && execution.state !== 'stopping',
      settling: execution.state === 'stopping',
    },
  }
}

/**
 * Route execution controls by owner. Planning supports cancellation only.
 */
export function executionControlTarget(
  execution: ExecutionItem | null | undefined,
  kind: ExecutionControlKind | 'stop',
): ExecutionStopTarget | null {
  if (!execution || execution.state === 'idle') return null
  if (!execution.allowed_actions.includes(kind)) return null
  if (execution.owner === 'workflow') {
    return execution.workflow_run_id ? { kind: 'workflow', workflowRunId: execution.workflow_run_id } : null
  }
  if (execution.owner === 'planning') {
    return kind === 'stop' && execution.planning_operation_id
      ? { kind: 'planning', operationId: execution.planning_operation_id } : null
  }
  return execution.owner === 'chat' || kind === 'stop' ? { kind: 'chat' } : null
}

export function executionControlKey(item: ExecutionItem): string {
  return item.workflow_run_id ?? item.planning_operation_id ?? 'chat'
}

export function executionControlLabel(item: ExecutionItem): string {
  if (item.owner === 'chat') return '主聊天'
  if (item.owner === 'planning') return '计划生成'
  return item.workflow_run_id ? `工作流 #${item.workflow_run_id.slice(-6)}` : '工作流'
}

export function guiPauseRequestBody(input: {
  commandId: string
  sessionId: string
  expectedRunRowVersion?: number | null
}): GuiPauseRequest {
  return {
    command_id: input.commandId,
    session_id: input.sessionId,
    expected_run_row_version: input.expectedRunRowVersion ?? null,
  }
}

/**
 * BUG-GUI-002 (P02): per-node execution projection derivation. A paused run
 * keeps its interrupted nodes' business status at `running`; the server
 * projects the execution state separately. `undefined` (pre-P02 server) is
 * conservative: only the business status shows, never a fabricated pause.
 */
export function nodeExecutionBadge(
  execution: NodeExecutionWire | null | undefined,
): string | null {
  if (execution === undefined || execution === null) return null
  if (execution.state === 'running') return null
  if (execution.state === 'paused' && execution.reason === 'provider_failure') return '模型请求中断，待恢复'
  return NODE_EXECUTION_LABELS[execution.state]
}

/** A suspended execution segment takes precedence over the node's running row. */
export function nodeStatusText(
  businessStatus: string,
  execution: NodeExecutionWire | null | undefined,
): string {
  const badge = nodeExecutionBadge(execution)
  return badge ?? businessStatus
}

/**
 * Primary node display status derived from effective execution state when
 * paused/pausing/needs_recovery, falling back to persisted node status.
 */
export function effectiveNodeDisplay(
  status: NodeDisplayStatus,
  execution: NodeExecutionWire | null | undefined,
): { status: NodeDisplayStatus; label: string; overridden: boolean } {
  const badge = nodeExecutionBadge(execution)
  if (badge === null || execution === undefined || execution === null) {
    return { status, label: displayStatusLabel(status), overridden: false }
  }
  const effectiveStatus: NodeDisplayStatus =
    execution.state === 'needs_recovery'
      ? 'blocked'
      : execution.state === 'pausing'
        ? 'draining'
        : execution.state === 'resuming'
          ? 'running'
          : 'paused'
  return { status: effectiveStatus, label: badge, overridden: true }
}

/**
 * Region clocks freeze while a pause is requested or settled: elapsed time
 * excludes the pausing/paused span instead of running a ghost timer. `stopping`
 * keeps its own semantics (cancel settlement, not a pause wait).
 */
export function executionTimingFrozen(
  execution: ExecutionView | null | undefined,
): boolean {
  return (
    execution?.state === 'pausing' ||
    execution?.state === 'paused' ||
    execution?.state === 'needs_recovery'
  )
}

/**
 * Pause entry for the ordinary chat turn (frozen `GuiPauseRequest`). The
 * session-scoped path mirrors the run- and plan-scoped pause routes; the
 * server route is coordinator-wired, so the GUI keeps this in one place.
 */
export const chatPausePath = (workspace: string, session: string) =>
  `${chatPath(workspace, session)}/pause`
