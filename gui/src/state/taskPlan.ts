import { ApiError, type ApiClient } from '../api/client'
import type { AttachmentRef } from '../api/attachments'
import { VisibleRecheck } from './visibleRecheck'
import type {
  PlanNodeEditWire,
  PlanWorkflowRequestWire,
  TaskPlanRunWire,
  TaskPlanViewWire,
} from '../api/types'
import { latestOperation, planningRequestKey, taskPlanPhase, type TaskPlanPhase } from '../views/lib/taskPlan'

export interface TaskPlanState {
  view: TaskPlanViewWire | null
  phase: TaskPlanPhase
  /** Load failure of the view itself; submission errors land on `error`. */
  loadError: string | null
  error: string | null
  notice: string | null
  busy: boolean
  /** A view fetch is in flight; the explicit start waits for it to settle. */
  refreshing: boolean
  revision: number
}

export function planningGenerationOf(view: TaskPlanViewWire | null) {
  return view?.generation ?? null
}

/**
 * Session-scoped task-plan controller over the server-owned PlanningBinding.
 * The store holds no local DAG truth: `view` is the GET projection, edits go
 * through typed commands, and events only schedule refetches.
 */
export class TaskPlanStore {
  private state: TaskPlanState = {
    view: null, phase: 'idle', loadError: null, error: null, notice: null, busy: false, refreshing: false, revision: 0,
  }
  private listeners = new Set<() => void>()
  private generation = 0
  private recheck = new VisibleRecheck(() => void this.syncExternal())
  private refreshChain: Promise<void> = Promise.resolve()
  private pollRefreshGeneration: number | null = null
  /** Node ids with unsaved editor buffers, reported by the review workspace.
   *  Plain state (not `TaskPlanState`) so typing never re-renders the panel. */
  private unsavedNodes: ReadonlySet<string> = new Set()
  /** Last submission identity: same key replays the same command on retry. */
  private pending: { key: string; request: PlanWorkflowRequestWire } | null = null
  private submitting = false
  private generationControlInFlight = false
  constructor(private client: ApiClient, readonly workspace: string, readonly session: string) {}
  getState = () => this.state
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener) } }
  private patch(value: Partial<TaskPlanState>) {
    this.state = { ...this.state, ...value, revision: this.state.revision + 1 }
    this.listeners.forEach((listener) => listener())
  }

  /** Plan-level unsaved-edit registry shared with the chat start guard. */
  get hasUnsavedEdits(): boolean {
    return this.unsavedNodes.size > 0
  }

  setUnsavedNodes(nodeIds: Iterable<string>) {
    this.unsavedNodes = new Set(nodeIds)
  }

  async start() {
    const generation = ++this.generation
    this.recheck.start()
    if (!globalThis.document?.hidden) await this.refresh(generation, true)
  }

  stop() {
    this.generation++
    this.recheck.stop()
    this.refreshChain = Promise.resolve()
    this.pollRefreshGeneration = null
    this.submitting = false
    this.generationControlInFlight = false
    this.patch({ busy: false, refreshing: false })
  }

  private alive(generation: number) { return generation === this.generation }

  /**
   * Fetch the authoritative view. Poll/event-triggered refreshes collapse
   * into one in-flight fetch; `force` (after a command) always runs its own
   * fetch chained after the current one, so the caller observes the
   * post-command version and "start" never reads a pre-save projection.
   */
  refresh(generation = this.generation, force = false): Promise<void> {
    if (!force) {
      if (this.pollRefreshGeneration === generation) return this.refreshChain
      this.pollRefreshGeneration = generation
    }
    const fetch = this.refreshChain.then(() => {
      if (!force && this.pollRefreshGeneration === generation) this.pollRefreshGeneration = null
      if (force || !globalThis.document?.hidden) return this.fetchView(generation, force)
    })
    this.refreshChain = fetch.catch(() => {})
    return fetch
  }

  private async fetchView(generation: number, force: boolean) {
    if (!this.alive(generation)) return
    this.patch({ refreshing: true })
    try {
      const current = this.state.view
      const readView = async () => {
        if (!force && current?.summary_revision) {
          const summary = await this.client.taskPlanSummary(this.workspace, this.session).catch(() => null)
          if (!this.alive(generation) || summary?.revision === current.summary_revision) return current
        }
        return this.client.taskPlanView(this.workspace, this.session)
      }
      const view = await readView()
      if (!this.alive(generation)) return
      this.patch({ view, phase: taskPlanPhase(view), loadError: null })
    } catch (error) {
      if (!this.alive(generation)) return
      this.patch({ loadError: error instanceof Error ? error.message : '规划状态读取失败' })
    } finally {
      if (this.alive(generation)) this.patch({ refreshing: false })
    }
  }

  /**
   * Reconcile from an external fact change (another panel/tab, reconnect):
   * the session store calls this when the execution snapshot moves.
   */
  syncExternal(): Promise<void> {
    return this.refresh(this.generation)
  }

  /** True when a planning operation is waiting on the Provider right now. */
  get generationControlsBlocked(): boolean {
    return this.generationControlInFlight || (this.state.busy && !this.submitting)
  }

  get generating(): boolean {
    return planningGenerationOf(this.state.view) !== null
  }

  /**
   * Generate from scratch or revise the current draft. The same
   * objective/base version reuses one command ID; a lost response replays.
   */
  async submit(objective: string, attachments: AttachmentRef[] = []) {
    const gen = this.generation
    if (this.state.busy) return
    const view = this.state.view
    if (this.generating) { this.patch({ error: '已有生成正在进行；可先取消再重试。' }); return }
    const bindingId = view?.binding?.planning_binding_id ?? null
    const hasEditableBinding = bindingId !== null && view?.binding?.current_draft_id != null
      && view.execution?.binding_started !== true
    const operation = hasEditableBinding ? 'revise' : 'generate'
    const baseVersion = operation === 'revise' ? view?.draft?.draft.row_version ?? 0 : 0
    const key = planningRequestKey(operation, objective, baseVersion)
    const command = this.pending?.key === key && !this.failed(this.state.view)
      ? this.pending.request.command_id
      : commandIdFor(operation)
    const request: PlanWorkflowRequestWire = {
      command_id: command,
      session_id: this.session,
      origin_interaction_id: `planning_${command}`,
      task: { objective, scope: [], constraints: [], source_refs: [] },
      ...(attachments.length > 0 ? { attachments } : {}),
      ...(hasEditableBinding ? { planning_binding_id: bindingId } : {}),
      base_draft_version: baseVersion,
      operation,
    }
    this.pending = { key, request }
    this.submitting = true
    this.patch({ busy: true, error: null, notice: operation === 'generate' ? '已提交生成请求。' : '已提交修改生成请求。' })
    try {
      await this.client.taskPlanGenerate(this.workspace, this.session, request)
      if (!this.alive(gen)) return
      this.pending = null
      await this.refresh(gen, true)
    } catch (error) {
      if (!this.alive(gen)) return
      if (error instanceof ApiError && error.status === 409) {
        // Same ID with a different payload: drop the retained identity.
        this.pending = null
      }
      this.patch({ error: error instanceof Error ? error.message : '生成请求失败', notice: null })
    } finally {
      if (this.alive(gen)) {
        this.submitting = false
        this.patch({ busy: this.generationControlInFlight })
      }
    }
  }

  private failed(view: TaskPlanViewWire | null): boolean {
    const operation = view === null ? null : latestOperation(view)
    return operation !== null && operation.status === 'failed'
  }

  /** Cancel the in-flight planning operation only; execution is never started. */
  async cancelGeneration() {
    const gen = this.generation
    if (this.generationControlsBlocked) return
    const operation = planningGenerationOf(this.state.view)
    if (operation === null) {
      this.patch({ error: '当前没有可取消的生成。' })
      return
    }
    this.generationControlInFlight = true
    this.patch({ busy: true, error: null })
    try {
      await this.client.taskPlanCancel(this.workspace, this.session, operation.planning_operation_id)
      if (!this.alive(gen)) return
      this.patch({ notice: '已取消本次生成；计划保持当前状态。' })
      await this.refresh(gen, true)
    } catch (error) {
      if (!this.alive(gen)) return
      this.patch({ error: error instanceof Error ? error.message : '取消失败' })
    } finally {
      if (this.alive(gen)) {
        this.generationControlInFlight = false
        this.patch({ busy: this.submitting })
      }
    }
  }

  /** Undo stack: draft versions recorded before each successful edit. */
  private editHistory = new Map<string, number[]>()

  get undoVersion(): number | null {
    const draftId = this.state.view?.draft?.draft.draft_id
    return draftId === undefined ? null : this.editHistory.get(draftId)?.at(-1) ?? null
  }

  private rememberEdit(draftId: string, version: number) {
    const history = this.editHistory.get(draftId) ?? []
    this.editHistory.set(draftId, [...history.slice(-19), version])
  }

  /** Retry identity for the explicit start: same exact plan → same command. */
  private startKey: string | null = null
  private startCommand: string | null = null
  private pauseKey: string | null = null
  private pauseCommand: string | null = null
  private changeKey: string | null = null
  private changeCommand: string | null = null
  private resumeKey: string | null = null
  private resumeCommand: string | null = null

  private handleCommandError(gen: number, error: unknown, fallback: string, suffix?: string, clear?: () => void) {
    if (!this.alive(gen)) return
    const stale = error instanceof ApiError && (error.status === 409 || error.status === 400)
    if (stale && clear) clear()
    const msg = error instanceof Error ? error.message : fallback
    this.patch({ error: stale && suffix ? `${msg}；${suffix}` : msg })
    if (stale) return this.refresh(gen, true)
  }

  private finishBusy(gen: number) {
    if (this.alive(gen)) this.patch({ busy: false })
  }

  /**
   * Explicit start (button). The request carries the exact draft version and
   * execution digest the user saw; a lost response replays the same command.
   */
  async startExecution() {
    const gen = this.generation
    if (this.state.busy) return
    const view = this.state.view
    const execution = view?.execution
    if (!execution?.allowed || !execution.digest || execution.draft_id === null || execution.draft_version === null) {
      this.patch({ error: '当前计划还不能开始；请先修复或等待校验完成。' })
      return
    }
    const key = JSON.stringify({ d: execution.draft_id, v: execution.draft_version, g: execution.digest })
    const command = this.startKey === key && this.startCommand !== null ? this.startCommand : `cmd_plan_start_${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
    this.startKey = key
    this.startCommand = command
    this.patch({ busy: true, error: null })
    try {
      const {run} = await this.client.taskPlanStart(this.workspace, this.session, {
        command_id: command,
        session_id: this.session,
        draft_id: execution.draft_id,
        draft_version: execution.draft_version,
        execution_digest: execution.digest,
        action_source: 'button',
        interaction_id: command,
      })
      if (!this.alive(gen)) return
      this.startKey = null
      this.startCommand = null
      this.patch({ notice: '已开始执行。' })
      await this.refresh(gen, true)
      if (this.alive(gen)) return run
    } catch (error) {
      await this.handleCommandError(gen, error, '开始失败', '计划已变化，请基于当前版本重试。', () => {
        this.startKey = null; this.startCommand = null
      })
    } finally {
      this.finishBusy(gen)
    }
  }

  /** Durable pause: closes later admission; Active nodes keep draining. */
  async pause(run: TaskPlanRunWire | null) {
    const gen = this.generation
    if (this.state.busy) return
    if (run?.row_version == null) {
      this.patch({ error: '当前没有可暂停的运行。' })
      return
    }
    const key = JSON.stringify({ run: run.workflow_run_id, version: run.row_version })
    const command = this.pauseKey === key && this.pauseCommand !== null
      ? this.pauseCommand
      : `cmd_plan_pause_${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
    this.pauseKey = key
    this.pauseCommand = command
    this.patch({ busy: true, error: null })
    try {
      await this.client.taskPlanPause(this.workspace, this.session, {
        command_id: command,
        session_id: this.session,
        workflow_run_id: run.workflow_run_id,
        expected_row_version: run.row_version,
      })
      if (!this.alive(gen)) return
      this.pauseKey = null
      this.pauseCommand = null
      this.patch({ notice: '正在暂停…' })
      await this.refresh(gen, true)
    } catch (error) {
      await this.handleCommandError(gen, error, '暂停失败', '运行状态已变化，请基于当前版本重试。', () => {
        this.pauseKey = null; this.pauseCommand = null
      })
    } finally {
      this.finishBusy(gen)
    }
  }

  /** Pause remaining admission and open a change-mode planning binding. */
  async prepareChange(run: TaskPlanRunWire | null) {
    const gen = this.generation
    if (this.state.busy) return
    if (run?.row_version == null) {
      this.patch({ error: '当前没有可修改的运行。' })
      return
    }
    const key = JSON.stringify({ run: run.workflow_run_id, version: run.row_version })
    const command = this.changeKey === key && this.changeCommand !== null
      ? this.changeCommand
      : `cmd_plan_change_${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
    this.changeKey = key
    this.changeCommand = command
    this.patch({ busy: true, error: null })
    try {
      await this.client.taskPlanChange(this.workspace, this.session, {
        command_id: command,
        session_id: this.session,
        origin_interaction_id: command,
        action_source: 'button',
        workflow_run_id: run.workflow_run_id,
        expected_row_version: run.row_version,
      })
      if (!this.alive(gen)) return
      this.changeKey = null
      this.changeCommand = null
      this.patch({ notice: '正在暂停，可修改后续计划。' })
      await this.refresh(gen, true)
    } catch (error) {
      await this.handleCommandError(gen, error, '准备修改失败', '运行状态已变化，请基于当前版本重试。', () => {
        this.changeKey = null; this.changeCommand = null
      })
    } finally {
      this.finishBusy(gen)
    }
  }

  async applyChange(decision: 'accept_change' | 'save_candidate' | 'reject_change') {
    const gen = this.generation
    if (this.state.busy) return
    const view = this.state.view
    const candidate = view?.candidate
    const run = view?.run
    if (candidate === null || candidate === undefined || candidate.digest === null || run === null || run === undefined) {
      this.patch({ error: '当前没有可决定的修改候选。' })
      return
    }
    if (decision === 'accept_change' && !candidate.stable) {
      this.patch({ error: '暂停完成后可应用修改。' })
      return
    }
    const command = `cmd_plan_${decision}_${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
    this.patch({ busy: true, error: null })
    try {
      await this.client.taskPlanApplyChange(this.workspace, this.session, {
        command_id: command,
        session_id: this.session,
        decision,
        action_source: 'button',
        interaction_id: command,
        candidate_digest: candidate.digest,
        expected_parent_row_version: candidate.expected_parent_row_version,
      })
      if (!this.alive(gen)) return
      this.patch({
        notice: decision === 'accept_change'
          ? '已采纳修改并继续执行后续步骤。'
          : decision === 'save_candidate'
            ? '修改已保存，任务仍暂停。'
            : '修改已放弃。',
      })
      await this.refresh(gen, true)
    } catch (error) {
      await this.handleCommandError(gen, error, '决定失败', '请基于当前版本重试。')
    } finally {
      this.finishBusy(gen)
    }
  }

  async resumeRun(run: TaskPlanRunWire | null) {
    const gen = this.generation
    if (this.state.busy) return
    if (run?.row_version == null) {
      this.patch({ error: '当前没有可继续的运行。' })
      return
    }
    const key = JSON.stringify({ run: run.workflow_run_id, version: run.row_version })
    const command = this.resumeKey === key && this.resumeCommand !== null
      ? this.resumeCommand
      : `cmd_plan_resume_${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
    this.resumeKey = key
    this.resumeCommand = command
    this.patch({ busy: true, error: null })
    try {
      await this.client.taskPlanResume(this.workspace, this.session, {
        command_id: command,
        session_id: this.session,
        workflow_run_id: run.workflow_run_id,
        expected_row_version: run.row_version,
      })
      if (!this.alive(gen)) return
      this.resumeKey = null
      this.resumeCommand = null
      this.patch({ notice: '已继续原计划。' })
      await this.refresh(gen, true)
    } catch (error) {
      if (!this.alive(gen)) return
      if (error instanceof ApiError && (error.status === 409 || error.status === 400)) {
        this.resumeKey = null
        this.resumeCommand = null
      }
      this.patch({ error: error instanceof Error ? error.message : '继续失败' })
      await this.refresh(gen, true)
    } finally {
      this.finishBusy(gen)
    }
  }

  async prepareRepair(run: TaskPlanRunWire | null) {
    const gen = this.generation
    if (this.state.busy) return
    if (run?.row_version == null) {
      this.patch({ error: '当前运行版本不可用，请刷新后重试。' })
      return
    }
    const command = `cmd_plan_repair_${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
    this.patch({ busy: true, error: null })
    try {
      await this.client.taskPlanRepair(this.workspace, this.session, {
        command_id: command,
        session_id: this.session,
        origin_interaction_id: command,
        action_source: 'button',
        workflow_run_id: run.workflow_run_id,
        expected_row_version: run.row_version,
      })
      if (!this.alive(gen)) return
      this.patch({ notice: '修复计划已生成。' })
      await this.refresh(gen, true)
      return this.alive(gen)
    } catch (error) {
      if (!this.alive(gen)) return
      this.patch({ error: error instanceof Error ? error.message : '无法生成修复计划' })
      await this.refresh(gen, true)
    } finally {
      this.finishBusy(gen)
    }
  }

  /**
   * One typed node edit (`/task-plan/nodes`): add/replace/remove/restore/
   * dependencies. Each attempt carries its own command ID bound to the
   * current base version: if a lost response actually landed, the retry hits
   * a version conflict and refreshes instead of applying the edit twice.
   */
  async editNode(action: PlanNodeEditWire['action'], payload: {
    nodeId?: string
    node?: PlanNodeEditWire['node']
    /** `dependencies` action only: the full parent set of `nodeId`. */
    dependsOn?: string[]
    restoreVersion?: number
    confirmImpact?: boolean
  }) {
    const gen = this.generation
    if (this.state.busy) return
    const view = this.state.view
    const binding = view?.binding
    const draft = view?.draft?.draft
    if (!binding || !draft || binding.current_draft_id !== draft.draft_id) {
      this.patch({ error: '当前没有可编辑的计划草稿。' })
      return
    }
    if (this.generating) { this.patch({ error: '生成进行中；请等待完成或取消后再编辑。' }); return }
    const draftVersion = draft.row_version
    const command = `cmd_plan_node_${action}_${payload.nodeId ?? payload.restoreVersion ?? 'x'}_${draftVersion}_${crypto.randomUUID().replace(/-/g, '').slice(0, 8)}`
    const body: PlanNodeEditWire = {
      command_id: command,
      binding_id: binding.planning_binding_id,
      expected_version: draftVersion,
      action,
      confirm_impact: payload.confirmImpact ?? false,
      ...(payload.nodeId !== undefined ? { node_id: payload.nodeId } : {}),
      ...(payload.node !== undefined ? { node: payload.node } : {}),
      ...(action === 'dependencies' && payload.dependsOn !== undefined ? { depends_on: payload.dependsOn } : {}),
      ...(payload.restoreVersion !== undefined ? { restore_version: payload.restoreVersion } : {}),
    }
    this.patch({ busy: true, error: null })
    try {
      const result = await this.client.taskPlanNodeEdit(this.workspace, this.session, body)
      if (!this.alive(gen)) return
      const succeeded = result.status === 'succeeded' && result.result_draft_version !== null
      if (succeeded && action !== 'restore') this.rememberEdit(draft.draft_id, draftVersion)
      if (!succeeded) this.patch({ error: '计划编辑未成功；请核对当前版本。' })
      await this.refresh(gen, true)
      return this.alive(gen) && succeeded
    } catch (error) {
      await this.handleCommandError(gen, error, '保存失败', '已刷新为服务端当前版本，请重试。')
    } finally {
      this.finishBusy(gen)
    }
  }

  async confirmNodeWriteAccess(draftId: string, expectedVersion: number, nodeId: string) {
    const gen = this.generation
    const view = this.state.view
    const binding = view?.binding
    const draft = view?.draft?.draft
    if (this.state.busy || this.generating || this.hasUnsavedEdits || binding?.mode !== 'initial' ||
        draft?.draft_id !== draftId || draft.row_version !== expectedVersion) {
      this.patch({error: '计划已变化或有未保存的编辑，请核对后重新确认。'})
      return
    }
    this.patch({busy: true, error: null})
    try {
      const result = await this.client.taskPlanEdit(this.workspace, this.session, {
        command_id: `cmd_plan_write_${crypto.randomUUID().replace(/-/g, '')}`,
        binding_id: binding.planning_binding_id,
        expected_version: expectedVersion,
        source: {
          ...draft.source,
          nodes: draft.source.nodes.map(node =>
            node.node_id === nodeId ? {...node, access_mode: 'write'} : node),
        },
        confirm_write_access: true,
      })
      if (!this.alive(gen)) return
      if (result.status === 'succeeded') this.rememberEdit(draftId, expectedVersion)
      else this.patch({error: '写入授权未保存，请查看当前计划。'})
    } catch (error) {
      if (this.alive(gen)) this.patch({error: error instanceof Error ? error.message : '写入授权未保存。'})
    } finally {
      if (this.alive(gen)) {
        await this.refresh(gen, true)
        if (this.alive(gen)) this.patch({busy: false})
      }
    }
  }

  /** Delivery repair: keep non-result references, replace the `result` deliverable. */
  async editDeliveries(requiredOutputs: Array<{ node_id: string; output_slot: string }>) {
    const gen = this.generation
    if (this.state.busy) return
    const view = this.state.view
    const binding = view?.binding
    const draft = view?.draft?.draft
    const metadata = view?.version?.node_metadata
    if (!binding || !draft || binding.current_draft_id !== draft.draft_id || !metadata) { this.patch({ error: '当前没有可编辑的计划草稿。' }); return }
    if (this.generating) { this.patch({ error: '生成进行中；请等待完成或取消后再编辑。' }); return }
    const command = `cmd_plan_delivery_${draft.row_version}_${crypto.randomUUID().replace(/-/g, '').slice(0, 8)}`
    this.patch({ busy: true, error: null })
    try {
      const result = await this.client.taskPlanEdit(this.workspace, this.session, {
        command_id: command,
        binding_id: binding.planning_binding_id,
        expected_version: draft.row_version,
        source: { ...draft.source, required_outputs: requiredOutputs },
        metadata,
      })
      if (!this.alive(gen)) return
      if (result.status === 'succeeded' && result.result_draft_version !== null) {
        this.rememberEdit(draft.draft_id, draft.row_version)
      } else {
        this.patch({ error: '交付结果未保存；请核对当前版本。' })
      }
      await this.refresh(gen, true)
    } catch (error) {
      if (!this.alive(gen)) return
      this.patch({ error: error instanceof Error ? error.message : '保存失败' })
    } finally {
      if (this.alive(gen)) this.patch({ busy: false })
    }
  }

  /** Undo the last accepted edit by restoring its preceding draft version. */
  async undoEdit() {
    const gen = this.generation
    if (this.state.busy) return
    const draftId = this.state.view?.draft?.draft.draft_id
    const history = draftId === undefined ? undefined : this.editHistory.get(draftId)
    const version = history?.at(-1)
    if (draftId === undefined || history === undefined || version === undefined) {
      this.patch({ error: '没有可撤回的编辑。' })
      return
    }
    const restored = await this.editNode('restore', { restoreVersion: version })
    if (this.alive(gen) && restored && this.editHistory.get(draftId) === history) {
      this.editHistory.set(draftId, history.slice(0, -1))
      this.patch({})
    }
  }
}

function commandIdFor(operation: 'generate' | 'revise'): string {
  const random = crypto.randomUUID().replace(/-/g, '').slice(0, 12)
  return `cmd_task_plan_${operation}_${random}`
}
