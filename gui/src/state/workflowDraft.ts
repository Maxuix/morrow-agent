import { ApiError, type ApiClient } from '../api/client'
import type {
  WorkflowDefinitionSourceWire,
  WorkflowDraftDiagnosticWire,
  WorkflowDraftViewWire,
} from '../api/types'
import { commandId } from '../views/lib/editor'

export interface WorkflowDraftScope {
  workspaceId: string
  draftId: string
}

export type DraftSaveState =
  | 'idle'
  | 'scheduled'
  | 'saving'
  | 'saved'
  | 'failed'
  | 'conflict'
  | 'unknown'

export type DraftCheckState = 'idle' | 'checking' | 'passed' | 'warning' | 'blocked'

export interface PendingDraftCommand {
  scope: WorkflowDraftScope
  commandId: string
  generation: number
  expectedRowVersion: number
  source: WorkflowDefinitionSourceWire
}

export interface WorkflowDraftControllerState {
  scope: WorkflowDraftScope | null
  serverSnapshot: WorkflowDraftViewWire | null
  localSource: WorkflowDefinitionSourceWire | null
  editGeneration: number
  acknowledgedGeneration: number
  pendingCommand: PendingDraftCommand | null
  /** A request whose outcome was not safely known, or which hit OCC. */
  unresolvedCommand: PendingDraftCommand | null
  externalDrift: WorkflowDraftViewWire | null
  saveState: DraftSaveState
  checkState: DraftCheckState
  diagnostics: WorkflowDraftDiagnosticWire[]
  error: string | null
  message: string | null
}

export interface WorkflowDraftControllerClient {
  updateWorkflowDraft(
    draftId: string,
    source: WorkflowDefinitionSourceWire,
    expectedRowVersion: number,
    commandId: string,
  ): Promise<WorkflowDraftViewWire>
  getWorkflowDraft(draftId: string): Promise<WorkflowDraftViewWire>
}

export interface DraftSaveOutcome {
  ok: boolean
  reason?: 'clean' | 'saved' | 'failed' | 'conflict' | 'unknown' | 'terminal'
}

type Waiter = (outcome: DraftSaveOutcome) => void

const DEFAULT_DEBOUNCE_MS = 400

function clone<T>(value: T): T {
  return structuredClone(value)
}

function sameSource(
  left: WorkflowDefinitionSourceWire | null,
  right: WorkflowDefinitionSourceWire | null,
): boolean {
  if (left === null || right === null) return left === right
  return JSON.stringify(comparableSource(left)) === JSON.stringify(comparableSource(right))
}

function ordered<T>(items: T[], key: (item: T) => string): T[] {
  return [...items].sort((a, b) => key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0)
}

function comparableSource(source: WorkflowDefinitionSourceWire): unknown {
  // Match the set validators on WorkflowMetadata, WorkflowDefinitionSource and AgentNodeSource.
  return sortKeys({
    ...source,
    name: source.name.normalize('NFC'),
    description: source.description.normalize('NFC'),
    tags: [...source.tags].sort(),
    edges: ordered(source.edges, edge => JSON.stringify(sortKeys(edge))),
    required_outputs: ordered(source.required_outputs, output => JSON.stringify(sortKeys(output))),
    nodes: ordered(source.nodes, node => node.node_id).map(node => ({
      ...node,
      input_bindings: ordered(node.input_bindings, item => item.input_name),
      output_contracts: ordered(node.output_contracts, item => item.slot),
      tool_requirements: node.tool_requirements === null
        ? null
        : ordered(node.tool_requirements, item => item.name),
    })),
  })
}

function checkStateFor(view: WorkflowDraftViewWire | null, dirty: boolean): DraftCheckState {
  if (view === null || dirty) return 'idle'
  if (view.draft.status === 'invalid' || view.draft.status === 'rejected') return 'blocked'
  if (view.draft.status === 'valid') {
    return view.draft.diagnostics.some(item => item.severity === 'warning') ? 'warning' : 'passed'
  }
  return 'idle'
}

function safeError(error: unknown): { message: string; state: DraftSaveState } {
  if (error instanceof ApiError) {
    if (error.status === 409) return { message: error.message, state: 'conflict' }
    if (error.status === 400 || error.status === 422) return { message: error.message, state: 'failed' }
    return { message: error.message, state: 'unknown' }
  }
  return {
    message: error instanceof Error ? error.message : '草稿保存失败',
    state: 'unknown',
  }
}

const EMPTY_STATE: WorkflowDraftControllerState = {
  scope: null,
  serverSnapshot: null,
  localSource: null,
  editGeneration: 0,
  acknowledgedGeneration: 0,
  pendingCommand: null,
  unresolvedCommand: null,
  externalDrift: null,
  saveState: 'idle',
  checkState: 'idle',
  diagnostics: [],
  error: null,
  message: null,
}

/**
 * Durable draft UI state machine. It owns no server truth: every successful
 * response becomes the server snapshot, while local edits remain separate
 * until the matching generation is acknowledged.
 */
export class WorkflowDraftController {
  private readonly listeners = new Set<() => void>()
  private readonly debounceMs: number
  private readonly makeCommandId: (scope: string) => string
  private state: WorkflowDraftControllerState = EMPTY_STATE
  private timer: ReturnType<typeof setTimeout> | null = null
  private scopeEpoch = 0
  private disposed = false
  private waiters: Waiter[] = []
  private reconciling = false

  constructor(
    private readonly client: WorkflowDraftControllerClient | ApiClient,
    options: { debounceMs?: number; makeCommandId?: (scope: string) => string } = {},
  ) {
    this.debounceMs = options.debounceMs ?? DEFAULT_DEBOUNCE_MS
    this.makeCommandId = options.makeCommandId ?? commandId
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => this.listeners.delete(listener)
  }

  getState = (): WorkflowDraftControllerState => this.state

  get dirty(): boolean {
    return (
      this.state.pendingCommand !== null ||
      this.state.unresolvedCommand !== null ||
      this.state.externalDrift !== null ||
      !sameSource(this.state.localSource, this.state.serverSnapshot?.draft.source ?? null)
    )
  }

  get scope(): WorkflowDraftScope | null {
    return this.state.scope
  }

  /** Load a new scope; late promises from the previous scope become inert. */
  load(scope: WorkflowDraftScope, view: WorkflowDraftViewWire): void {
    this.clearTimer()
    this.scopeEpoch += 1
    this.reconciling = false
    this.resolveWaiters({ ok: false, reason: 'failed' })
    this.state = {
      scope: { ...scope },
      serverSnapshot: clone(view),
      localSource: clone(view.draft.source),
      editGeneration: 0,
      acknowledgedGeneration: 0,
      pendingCommand: null,
      unresolvedCommand: null,
      externalDrift: null,
      saveState: 'saved',
      checkState: checkStateFor(view, false),
      diagnostics: clone(view.draft.diagnostics),
      error: null,
      message: '已读取服务器草稿。',
    }
    this.notify()
  }

  /** Mark the editor empty without persisting a source or task body. */
  clear(): void {
    this.clearTimer()
    this.scopeEpoch += 1
    this.reconciling = false
    this.resolveWaiters({ ok: false, reason: 'failed' })
    this.state = { ...EMPTY_STATE }
    this.notify()
  }

  edit(source: WorkflowDefinitionSourceWire): boolean {
    const snapshot = this.state.serverSnapshot
    if (
      this.disposed ||
      snapshot === null ||
      snapshot.draft.status === 'frozen' ||
      snapshot.draft.status === 'rejected' ||
      this.state.scope === null
    ) {
      return false
    }
    const next = clone(source)
    const generation = this.state.editGeneration + 1
    const dirty = !sameSource(next, snapshot.draft.source)
    const blocked = this.state.unresolvedCommand !== null || this.state.externalDrift !== null
    this.state = {
      ...this.state,
      localSource: next,
      editGeneration: generation,
      saveState: blocked ? this.state.saveState : this.state.pendingCommand !== null ? 'saving' : dirty ? 'scheduled' : 'idle',
      checkState: checkStateFor(snapshot, dirty || blocked),
      error: blocked ? this.state.error : null,
      message: blocked ? this.state.message : dirty ? '有未保存修改。' : '修改已恢复为已保存内容。',
    }
    this.notify()
    if (dirty && !blocked) this.schedule(this.debounceMs)
    else this.clearTimer()
    if (!dirty && !blocked && this.state.pendingCommand === null) {
      this.resolveWaiters({ ok: true, reason: 'clean' })
    }
    return true
  }

  /** Force the latest local payload into the serial update queue. */
  flush(): void {
    this.clearTimer()
    void this.startSave()
  }

  /** Wait until the latest local generation has been confirmed by Core. */
  saveNow(): Promise<DraftSaveOutcome> {
    if (this.disposed || this.state.serverSnapshot === null || this.state.localSource === null) {
      return Promise.resolve({ ok: false, reason: 'failed' })
    }
    if (this.state.serverSnapshot.draft.status === 'frozen' || this.state.serverSnapshot.draft.status === 'rejected') {
      return Promise.resolve({ ok: false, reason: 'terminal' })
    }
    if (this.state.externalDrift !== null) return Promise.resolve({ ok: false, reason: 'conflict' })
    if (this.state.unresolvedCommand !== null) {
      return Promise.resolve({
        ok: false,
        reason: this.state.saveState === 'conflict' ? 'conflict' : 'unknown',
      })
    }
    if (!this.dirty && this.state.pendingCommand === null) {
      return Promise.resolve({ ok: true, reason: 'clean' })
    }
    return new Promise(resolve => {
      this.waiters.push(resolve)
      this.clearTimer()
      if (this.state.pendingCommand === null && this.state.unresolvedCommand === null) {
        void this.startSave()
      }
    })
  }

  /** Apply a refresh only if it still belongs to the snapshot that requested it. */
  observeServer(
    view: WorkflowDraftViewWire,
    baseline: WorkflowDraftViewWire,
  ): 'matched' | 'conflict' | 'failed' {
    if (this.disposed || this.state.serverSnapshot !== baseline || this.state.scope === null
      || this.state.pendingCommand !== null || this.state.unresolvedCommand !== null
      || baseline.draft.draft_id !== view.draft.draft_id) return 'failed'
    if (!sameSource(baseline.draft.source, view.draft.source)
      || (this.dirty && baseline.draft.row_version !== view.draft.row_version)) {
      this.recordExternalDrift(view)
      return 'conflict'
    }
    if (!this.dirty) this.load(this.state.scope, view)
    return 'matched'
  }

  /** Check an uncertain save against its original version and command key. */
  async reconcile(): Promise<'matched' | 'conflict' | 'failed'> {
    const { scope, unresolvedCommand: command, serverSnapshot: baseline } = this.state
    if (scope === null || baseline === null || this.reconciling || this.state.pendingCommand !== null) return 'failed'
    const epoch = this.scopeEpoch
    const current = () => !this.disposed && epoch === this.scopeEpoch
    this.reconciling = true
    let replaying = false
    try {
      const view = await this.client.getWorkflowDraft(scope.draftId)
      if (!current()) return 'failed'
      if (command === null) return this.observeServer(view, baseline)
      const sameVersion = view.draft.row_version === command.expectedRowVersion
      const nextVersion = view.draft.row_version === command.expectedRowVersion + 1
        && sameSource(command.source, view.draft.source)
      if (!sameVersion && !nextVersion) {
        this.recordExternalDrift(view)
        return 'conflict'
      }
      replaying = true
      const confirmed = await this.send(command)
      if (!current()) return 'failed'
      if (confirmed.draft.row_version !== command.expectedRowVersion + 1
        || !sameSource(command.source, confirmed.draft.source)) {
        this.recordExternalDrift(confirmed)
        return 'conflict'
      }
      this.acknowledge(command, confirmed)
      return this.state.externalDrift === null ? 'matched' : 'conflict'
    } catch (error) {
      if (!current()) return 'failed'
      const safe = safeError(error)
      // Only a definitive failed replay can clear an unresolved command without a commit.
      const definitive = replaying && safe.state === 'failed'
      this.state = {
        ...this.state,
        unresolvedCommand: definitive ? null : this.state.unresolvedCommand,
        saveState: replaying ? safe.state : this.state.saveState,
        error: safe.message,
        message: '无法核对服务器结果。',
      }
      this.notify()
      return safe.state === 'conflict' ? 'conflict' : 'failed'
    } finally {
      if (current()) this.reconciling = false
    }
  }

  private recordExternalDrift(view: WorkflowDraftViewWire): void {
    this.clearTimer()
    this.state = {
      ...this.state,
      externalDrift: clone(view),
      saveState: 'conflict',
      checkState: 'idle',
      error: '服务器版本与本地修改不同。',
      message: '服务器版本已变化，本地内容仍保留。',
    }
    this.resolveWaiters({ ok: false, reason: 'conflict' })
    this.notify()
  }

  /** Drop only local, unacknowledged input; it never deletes the durable Draft. */
  discardLocal(): void {
    const { serverSnapshot, pendingCommand, unresolvedCommand, externalDrift, editGeneration } = this.state
    if (serverSnapshot === null) return
    this.clearTimer()
    const command = pendingCommand ?? unresolvedCommand
    if (command === null) {
      const snapshot = externalDrift ?? serverSnapshot
      this.state = {
        ...this.state,
        serverSnapshot: snapshot,
        localSource: clone(snapshot.draft.source),
        acknowledgedGeneration: editGeneration,
        externalDrift: null,
        saveState: 'saved',
        checkState: checkStateFor(snapshot, false),
        diagnostics: clone(snapshot.draft.diagnostics),
        error: null,
        message: '已放弃未保存修改，恢复服务器草稿。',
      }
      this.resolveWaiters({ ok: true, reason: 'clean' })
    } else {
      // Keep the sent source until its outcome is known. A late acknowledgement
      // must not schedule another write to restore the old server source.
      this.state = {
        ...this.state,
        localSource: clone(command.source),
        editGeneration: command.generation,
        message: '已放弃未发送的修改，保留待核对的保存记录。',
      }
    }
    this.notify()
  }

  /** React may reactivate the same instance after effect cleanup. */
  activate(): void {
    this.disposed = false
    if (this.dirty && this.state.unresolvedCommand === null && this.state.externalDrift === null) this.schedule(this.debounceMs)
  }

  dispose(): void {
    this.disposed = true
    this.clearTimer()
    this.scopeEpoch += 1
    this.reconciling = false
    if (this.state.pendingCommand !== null) {
      this.state = {
        ...this.state,
        unresolvedCommand: this.state.pendingCommand,
        pendingCommand: null,
        saveState: 'unknown',
        message: '保存结果未确认，请重新读取服务器结果。',
      }
    }
    this.resolveWaiters({ ok: false, reason: 'failed' })
    // Subscribers own their unsubscribe; StrictMode reuses this instance.
  }

  private schedule(delay: number): void {
    this.clearTimer()
    if (this.disposed) return
    this.timer = setTimeout(() => {
      this.timer = null
      void this.startSave()
    }, delay)
  }

  private clearTimer(): void {
    if (this.timer !== null) clearTimeout(this.timer)
    this.timer = null
  }

  private async startSave(): Promise<void> {
    const { scope, serverSnapshot, localSource, pendingCommand, unresolvedCommand } = this.state
    if (
      this.disposed ||
      scope === null ||
      serverSnapshot === null ||
      localSource === null ||
      pendingCommand !== null ||
      unresolvedCommand !== null ||
      this.state.externalDrift !== null ||
      !this.dirty
    ) {
      if (!this.dirty && pendingCommand === null && unresolvedCommand === null) {
        this.resolveWaiters({ ok: true, reason: 'clean' })
      }
      return
    }
    const command: PendingDraftCommand = {
      scope: { ...scope },
      commandId: this.makeCommandId('draft_update'),
      generation: this.state.editGeneration,
      expectedRowVersion: serverSnapshot.draft.row_version,
      source: clone(localSource),
    }
    const epoch = this.scopeEpoch
    this.state = {
      ...this.state,
      pendingCommand: command,
      saveState: 'saving',
      message: '正在保存并校验工作流…',
      error: null,
    }
    this.notify()
    try {
      const view = await this.send(command)
      this.handleSuccess(epoch, command, view)
    } catch (error) {
      this.handleFailure(epoch, command, error)
    }
  }

  private send(command: PendingDraftCommand): Promise<WorkflowDraftViewWire> {
    return this.client.updateWorkflowDraft(
      command.scope.draftId, clone(command.source), command.expectedRowVersion, command.commandId,
    )
  }

  private handleSuccess(epoch: number, command: PendingDraftCommand, view: WorkflowDraftViewWire): void {
    if (
      this.disposed ||
      epoch !== this.scopeEpoch ||
      this.state.pendingCommand?.commandId !== command.commandId ||
      this.state.scope?.draftId !== command.scope.draftId
    ) return
    this.acknowledge(command, view)
  }

  private acknowledge(command: PendingDraftCommand, view: WorkflowDraftViewWire): void {
    const localSource = this.state.editGeneration === command.generation
      ? clone(view.draft.source)
      : this.state.localSource
    const stillDirty = !sameSource(localSource, view.draft.source)
    const drift = this.state.externalDrift
    const externalDrift = drift !== null && view.draft.row_version < drift.draft.row_version ? drift : null
    this.state = {
      ...this.state,
      serverSnapshot: clone(view),
      localSource,
      pendingCommand: null,
      acknowledgedGeneration: Math.max(this.state.acknowledgedGeneration, command.generation),
      diagnostics: clone(view.draft.diagnostics),
      externalDrift,
      saveState: externalDrift ? 'conflict' : stillDirty ? 'scheduled' : 'saved',
      checkState: checkStateFor(view, stillDirty || externalDrift !== null),
      error: externalDrift ? this.state.error : null,
      message: externalDrift ? this.state.message : stillDirty ? '上一笔修改已保存，正在保存最新修改…' : view.draft.status === 'valid' ? '草稿已保存并检查。' : '草稿已保存，请处理检查问题。',
      unresolvedCommand: null,
    }
    this.notify()
    if (externalDrift !== null) this.resolveWaiters({ ok: false, reason: 'conflict' })
    else if (stillDirty) this.schedule(0)
    else this.resolveWaiters({ ok: true, reason: 'saved' })
  }

  private handleFailure(epoch: number, command: PendingDraftCommand, error: unknown): void {
    if (
      this.disposed ||
      epoch !== this.scopeEpoch ||
      this.state.pendingCommand?.commandId !== command.commandId ||
      this.state.scope?.draftId !== command.scope.draftId
    ) return
    const safe = safeError(error)
    this.state = {
      ...this.state,
      pendingCommand: null,
      unresolvedCommand: safe.state === 'failed' ? null : command,
      saveState: safe.state,
      checkState: 'idle',
      error: safe.message,
      message: safe.state === 'conflict' ? '保存冲突已暂停自动重试，请核对服务器版本。' : safe.state === 'unknown' ? '保存结果未知，请先核对服务器状态。' : '草稿保存失败；本地修改仍保留。',
    }
    this.resolveWaiters({ ok: false, reason: safe.state === 'unknown' ? 'unknown' : safe.state === 'conflict' ? 'conflict' : 'failed' })
    this.notify()
  }

  private resolveWaiters(outcome: DraftSaveOutcome): void {
    if (this.waiters.length === 0) return
    const waiters = this.waiters
    this.waiters = []
    for (const waiter of waiters) waiter(outcome)
  }

  private notify(): void {
    for (const listener of this.listeners) listener()
  }
}

function sortKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortKeys)
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .sort(([left], [right]) => left.localeCompare(right))
        .map(([key, item]) => [key, sortKeys(item)]),
    )
  }
  return value
}
