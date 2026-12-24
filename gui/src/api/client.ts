import type { CommandEvidencePage, GitReview, ReviewedPatch, ChangePage, ChangeDiff, RestoreOperation, ChangeSelection } from './changes'
import { attachmentPath, type AttachmentWire, type FileSearch } from './attachments'
import type { ChatSettings, ChatSettingsView, ProviderSettingsView, ComputerUseSettings, ComputerUseSettingsView, ComputerWindowCandidates, ComputerWindowSelection, ComputerWindowSelectionRequest } from './settings'
export type {
  ArchiveGuardInput,
  ArchivePreconditionWire,
  CommandReceiptLookup,
  LocateSessionResponse,
  SessionActionAvailability,
  SessionActionsResponse,
  SessionMetadata,
} from './types'
export interface WorkspaceEntry {
  workspace_id: string
  path: string
  display_name: string
  available: boolean
  last_used_at: string | null
  git_root: string | null
  binding_epoch?: number
  removed?: boolean
}
export interface WorkspaceList {
  items: WorkspaceEntry[]
  revision: number
  receipt_owner_id?: string
}
export interface WorkspaceResult {
  workspace: WorkspaceEntry
  revision: number
  disposition: string
  binding_epoch?: number
}
export interface WorkspaceSummaryWire {
  workspace_id: string
  display_name: string
  path: string
  removed?: boolean
  available?: boolean
  old_path?: string
}
export type WorkspaceResolutionOutcome =
  | 'reuse_existing'
  | 'create_new'
  | 'revive_removed'
  | 'relink_ready'
  | 'blocked_owned_by_other'
  | 'already_exists'
  | 'missing_target'
  | 'invalid_path'
export interface WorkspaceResolutionPreview {
  action: 'open' | 'create' | 'relink'
  revision: number
  input_path: string
  canonical_path: string | null
  resolved_root: string | null
  directory_token: string | null
  git_root: string | null
  predicted: boolean
  outcome: WorkspaceResolutionOutcome
  scope_widened: boolean
  requires_confirmation: boolean
  confirmation_reasons: string[]
  matched_workspace: WorkspaceSummaryWire | null
  target_workspace: WorkspaceSummaryWire | null
  owner_workspace: WorkspaceSummaryWire | null
  stale_similar_workspaces: { workspace_id: string; display_name: string; path: string }[]
}
export interface WorkspaceCommandReceiptResponse {
  found: boolean
  matched: boolean
  receipt: {
    command_id: string
    operation: string
    result_kind: string | null
    result_id: string | null
    created_at: string
  } | null
}
export interface DirectoryListing {roots?:string[];path?:string;parent?:string|null;items?:{name:string;path:string}[];truncated?:boolean}
import { chatPath, type ActivitySnapshot, type ChatCapabilities, type ChatSnapshot, type TimelinePage, type InteractionInput, type Receipt, type ChatSessionEnvelope, type RecoveryStatus, type RecoveryView } from './chat'
import type { ActivityRecovery } from './activity'
import type { NodeSteerReceipt, WorkflowCardView, WorkflowOperation, WorkflowRunAction } from './chat'
import type { ManagementCommand, ManagementQueries } from './management'
/**
 * Typed client for the Morrow Core API (`/v1`).
 *
 * Same-origin in production (the Core server serves the prebuilt bundle) and
 * the Vite dev proxy forwards `/v1`, so `baseUrl` is always the relative `''`.
 * A bearer token is optional for compatibility with headless `serve`; the
 * local GUI leaves it empty and relies on its same-origin loopback boundary.
 *
 * Editor mutations use the same authenticated JSON API and Core command bus.
 */
import type {
  ArchiveGuardInput,
  ArchivePreconditionWire,
  CommandReceiptLookup,
  ReplanViewWire,  GraphPlanningRequestWire,
  TaskGraphDraftWire,
  OrchestrationPolicyWire,
  OrchestrationPoliciesWire,
  AgentDefinitionSourceWire,
  ApprovalDecisionWire,
  ApprovalResolveResultWire,
  FutureGraphPatchWire,
  PatchApplyResultWire,
  PatchValidationWire,
  RerunResultWire,
  RunControlResultWire,
  AgentDefinitionVersionWire,
  AgentDefinitionViewWire,
  AgentRunEnvelopeWire,
  AgentRunObservationWire,
  ApprovalWire,
  ApprovalsListWire,
  ArtifactWire,
  CheckpointsPreviewResponse,
  EventsPageWire,
  LocateSessionResponse,
  MetaWire,
  ModelRefWire,
  NodeViewEnvelopeWire,
  NodeViewWire,
  RunViewEnvelopeWire,
  RunViewWire,
  SessionActionsResponse,
  SessionEnvelopeWire,
  SessionMetadata,
  SessionWire,
  SessionsPageWire,
  SnapshotWire,
  ArtifactContractCatalogWire,
  ProviderCatalogWire,
  SkillCatalogWire,
  ToolCatalogWire,
  WorkflowDefinitionSourceWire,
  WorkflowDefinitionViewWire,
  WorkflowDraftDiagnosticWire,
  WorkflowDraftViewWire,
  TaskEnvelopeWire,
  TaskRunWire,
  TaskArtifactContentWire,
  TaskArtifactsWire,
  TaskPlanRunCommandWire,
  TaskPlanViewWire,
  PlanningOperationWire,
  PlanWorkflowRequestWire,
  PlanNodeEditWire,
  EditPlanRequestWire,
  StartWorkflowPlanRequestWire,
  WorkflowRunWire,
  AgentPresetCatalogWire,
  SelectionChoiceWire,
  WorkspaceFileInfoWire,
  WorkspaceFileReadWire,
  WorkspaceFileTreeWire,
  WorkspaceFileWriteWire,
  PreviewWire,
} from './types'

export interface ApiErrorDetail {
  modelId?: string
  httpStatus?: number
}

export type ApiErrorCategory = 'not_found' | 'forbidden' | 'timeout' | 'network' | 'unavailable' | 'invalid_response' | 'client' | 'unknown'

const isTimeout = (e: unknown) =>
  (e instanceof DOMException || e instanceof Error) && (e.name === 'TimeoutError' || e.name === 'AbortError')

export const classifyApiError = (e: unknown): ApiErrorCategory =>
  e instanceof ApiError ? e.category : isTimeout(e) ? 'timeout' : 'unknown'

export const isAmbiguousApiError = (e: unknown): boolean =>
  e instanceof ApiError
    ? e.status === 0 ||
      e.status >= 500 ||
      e.code === 'timeout' ||
      e.code === 'network_error' ||
      e.code === 'invalid_response'
    : isTimeout(e)

function errorCategoryOf(s: number, c: string): ApiErrorCategory {
  if (c === 'timeout' || s === 408 || s === 504) return 'timeout'
  if (c === 'network_error' || s === 0) return 'network'
  if (c === 'invalid_response') return 'invalid_response'
  if (s === 403 || c === 'forbidden' || c === 'cross_workspace') return 'forbidden'
  if (s >= 500 || c === 'unavailable' || c === 'busy') return 'unavailable'
  if (s === 404 && (c === 'not_found' || c === 'file_not_found')) return 'not_found'
  return s >= 400 && s < 500 ? 'client' : 'unknown'
}

export class ApiError extends Error {
  readonly category: ApiErrorCategory
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly retryAfterSeconds: number | null = null,
    readonly diagnostics: WorkflowDraftDiagnosticWire[] = [],
    readonly admissionRejected = false,
    readonly detail: ApiErrorDetail | null = null,
    readonly details: Record<string, unknown> | null = null,
  ) {
    super(message)
    this.name = 'ApiError'
    this.category = errorCategoryOf(status, code)
  }
}

/** Map structured API failures to user-facing messages without guessing from free-form text. */
export function formatApiError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    if (error.code === 'timeout') return '请求超时，请重试。'
    if (error.status === 0 || error.code === 'network_error') {
      return '无法连接到服务，请检查本地服务是否正在运行。'
    }
    if (error.code === 'invalid_response') {
      return '服务响应损坏或格式无效，请重试。'
    }
    if (error.code === 'model_not_found') {
      return error.detail?.modelId ? `找不到模型 ${error.detail.modelId}` : '找不到所选模型'
    }
    if (error.code === 'unknown') {
      if (error.status === 404) return '请求的资源或接口不存在（404）。'
      if (error.status >= 500) return `服务暂时不可用（HTTP ${error.status}），请稍后重试。`
      return `请求失败（HTTP ${error.status}）。`
    }
    return error.message || fallback
  }
  if (error instanceof Error && !(error instanceof SyntaxError) && !(error instanceof TypeError)) {
    return error.message || fallback
  }
  return fallback
}

export interface ApiClientOptions {
  /** Always `''` (relative, same-origin); injectable only for tests. */
  baseUrl: string
  token: string
  fetchImpl?: typeof fetch
  workspaceId?: string
}

// Type aliases (not interfaces) so they stay assignable to the query()
// Record parameter without an explicit index signature.
export type ListParams = {
  cursor?: string
  limit?: number
}

export type TaskArtifactSelectors = {
  task_run_id?: string
  workflow_run_id?: string
  node_run_id?: string
}

export type WorkspaceFileTreeParams = {
  after?: string
  limit?: number
}

const enc = encodeURIComponent

export class ApiClient {
  private readonly baseUrl: string
  private readonly token: string
  readonly workspaceId?: string
  private readonly fetchImpl: typeof fetch

  constructor({ baseUrl, token, fetchImpl, workspaceId }: ApiClientOptions) {
    this.baseUrl = baseUrl.replace(/\/+$/, '')
    this.token = token
    this.workspaceId = workspaceId
    this.fetchImpl = fetchImpl ?? ((...args) => fetch(...args))
  }

  scopePath(path: string): string {
    return this.workspaceId && path.startsWith('/v1/') && !path.startsWith('/v1/workspaces') && !path.startsWith('/v1/directories')
      ? this.wsPath(path.slice(3)) : path
  }
  private wsPath(suffix = '', workspace = this.workspaceId ?? ''): string {
    return `/v1/workspaces/${enc(workspace)}${suffix}`
  }
  private chatUrl(workspace: string, session: string, suffix = ''): string {
    return chatPath(workspace, session) + suffix
  }
  private authHeaders(): Record<string, string> {
    return this.token ? { authorization: `Bearer ${this.token}` } : {}
  }
  workspaces(): Promise<WorkspaceList> { return this.get('/v1/workspaces') }
  directories(path?: string): Promise<DirectoryListing> { return this.get('/v1/directories' + query({path})) }
  resolveWorkspace(body: {
    action: 'open' | 'create' | 'relink'
    path: string
    name?: string
    workspace_id?: string
  }): Promise<WorkspaceResolutionPreview> {
    return this.post('/v1/workspaces/resolve', body)
  }
  workspaceCommandReceipt(body: {
    receipt_owner_id: string
    command_id: string
    operation: string
    workspace_id?: string | null
    payload: Record<string, unknown>
  }): Promise<WorkspaceCommandReceiptResponse> {
    return this.post('/v1/workspaces/command-receipt', body)
  }
  registerWorkspace(body: {
    command_id: string
    action: 'open' | 'create'
    path: string
    name?: string
    display_name?: string
    expected_revision?: number
    expected_root?: string
    expected_workspace_id?: string
    expected_outcome?: string
    expected_directory_token?: string
  }): Promise<WorkspaceResult> { return this.post('/v1/workspaces', body) }
  manageWorkspace(workspace: string, action: string, body: {
    command_id: string
    expected_revision: number
    display_name?: string
    path?: string
    expected_old_path?: string
    expected_root?: string
    expected_directory_token?: string
  }): Promise<WorkspaceResult> { return this.post(this.wsPath(`/${action}`, workspace), body) }
  sessionMetadata(workspace:string, session:string, body:{command_id:string;expected_revision:number;title?:string;pinned?:boolean}): Promise<{metadata:SessionMetadata}> { return this.request('PATCH',this.chatUrl(workspace,session,'/metadata'),body) }
  sessionActions(workspace: string, session: string): Promise<SessionActionsResponse> {
    return this.get(this.chatUrl(workspace, session, '/actions'))
  }
  commandReceipt(workspace: string, commandId: string): Promise<CommandReceiptLookup> {
    return this.get(this.wsPath(`/commands/${enc(commandId)}`, workspace))
  }
  async sessionLifecycle(
    workspace: string,
    session: string,
    action: 'archive' | 'unarchive',
    updated: string,
    commandId: string,
  ): Promise<{ session: SessionWire; disposition?: string }> {
    const response = await this.post<{
      session: SessionWire
      disposition?: string
      receipt?: { disposition?: string }
    }>(this.chatUrl(workspace, session, `/${action}`), {
      command_id: commandId,
      expected_updated_at: updated,
    })
    const disposition = response.disposition ?? response.receipt?.disposition
    return disposition !== undefined ? { session: response.session, disposition } : { session: response.session }
  }
  sessionFork(
    workspace: string,
    session: string,
    commandId: string,
    options: { checkpoint_id?: string; edit_record_id?: string; expected_end_record_id?: string } = {},
  ): Promise<{ session: SessionWire; disposition?: string; empty_prefix?: boolean }> {
    return this.post(this.chatUrl(workspace, session, '/fork'), { command_id: commandId, ...options })
  }
  sessionCheckpoints(workspace: string, session: string): Promise<CheckpointsPreviewResponse> {
    return this.get(this.chatUrl(workspace, session, '/checkpoints'))
  }
  searchSessions(
    workspace: string,
    search = '',
    archived = false,
    cursor?: string,
    includeExecution = false,
    limit = 100,
    options?: { includeOrderDigest?: boolean; expectedOrderDigest?: string },
  ): Promise<SessionsPageWire> {
    return this.get(chatPath(workspace) + query({
      search,
      archived: String(archived),
      cursor,
      include_execution: String(includeExecution),
      limit,
      include_order_digest: options?.includeOrderDigest ? 'true' : undefined,
      expected_order_digest: options?.expectedOrderDigest,
    }))
  }
  locateSession(
    workspace: string,
    session: string,
    params: { search?: string; archived?: boolean; includeExecution?: boolean; windowSize?: number } = {},
  ): Promise<LocateSessionResponse> {
    return this.get(this.chatUrl(workspace, session, '/locate') + query({
      search: params.search ?? '',
      archived: String(params.archived ?? false),
      include_execution: String(params.includeExecution ?? false),
      window_size: params.windowSize ?? 1000,
    }))
  }
  async getTaskInWorkspace(workspace: string, taskId: string): Promise<TaskRunWire> {
    return (await this.get<TaskEnvelopeWire>(this.wsPath(`/tasks/${enc(taskId)}`, workspace))).task
  }
  async cancelTaskInWorkspace(
    workspace: string,
    taskId: string,
    expectedRowVersion: number,
    commandId: string,
    archiveGuard?: ArchiveGuardInput,
  ): Promise<{ task?: TaskRunWire; archive_precondition?: ArchivePreconditionWire | null; disposition?: string }> {
    const body: Record<string, unknown> = {
      command_id: commandId,
      expected_row_version: expectedRowVersion,
      ...(archiveGuard !== undefined ? { archive_guard: archiveGuard } : {}),
    }
    const response = await this.post<{
      result?: { task?: TaskRunWire; archive_precondition?: ArchivePreconditionWire | null }
      receipt?: { disposition?: string }
    }>(this.wsPath(`/tasks/${enc(taskId)}/cancel`, workspace), body)
    return {
      task: response.result?.task,
      archive_precondition: response.result?.archive_precondition,
      disposition: response.receipt?.disposition,
    }
  }
  async cancelTask(taskId:string, revision:number, commandId:string): Promise<TaskRunWire | undefined> {
    const response = await this.post<{result?: {task?: TaskRunWire}}>(`/v1/tasks/${enc(taskId)}/cancel`, {command_id:commandId,expected_row_version:revision})
    return response.result?.task
  }
  capabilities(): Promise<ChatCapabilities> { return this.get('/v1/capabilities') }
  async createChatSession(workspace: string, commandId: string): Promise<SessionWire> {
    return (await this.postResult<{session: SessionWire}>(chatPath(workspace), {command_id: commandId})).session
  }
  chatSession(workspace: string, session: string): Promise<ChatSessionEnvelope> {
    return this.get(this.chatUrl(workspace, session))
  }
  chatSnapshot(workspace: string, session: string): Promise<ChatSnapshot> {
    return this.get(this.chatUrl(workspace, session, '/snapshot'))
  }
  chatActivitySnapshot(workspace: string, session: string): Promise<ActivitySnapshot> {
    return this.get(this.chatUrl(workspace, session, '/snapshot?activity_schema=1'))
  }
  chatActivities(workspace: string, session: string): Promise<ActivityRecovery> {
    return this.get(this.chatUrl(workspace, session, '/activities'))
  }
  chatNodeSteer(workspace: string, session: string, body: {
    command_id: string; workflow_run_id: string; node_run_id: string; text: string
    expected_revision?: string
  }): Promise<NodeSteerReceipt> {
    return this.post(this.chatUrl(workspace, session, '/task-plan/node-steer'), { ...body, session_id: session })
  }
  chatHistory(workspace: string, session: string, before: string): Promise<TimelinePage> {
    return this.get(this.chatUrl(workspace, session, '/timeline') + query({before, limit: 50}))
  }
  chatContent(workspace: string, session: string, record: string): Promise<{content: string}> {
    return this.get(this.chatUrl(workspace, session, '/content/' + enc(record)))
  }
  async chatSend(workspace: string, session: string, input: InteractionInput): Promise<Receipt> {
    return (await this.post<{receipt: Receipt}>(this.chatUrl(workspace, session, '/interactions'), input)).receipt
  }
  async chatReceipt(workspace: string, session: string, id: string): Promise<Receipt> {
    return (await this.get<{receipt: Receipt}>(this.chatUrl(workspace, session, '/interactions/' + enc(id)))).receipt
  }
  async chatDiscard(workspace: string, session: string, id: string): Promise<Receipt | null> {
    return (await this.post<{receipt: Receipt | null}>(this.chatUrl(workspace, session, `/interactions/${enc(id)}/discard`), {})).receipt
  }
  chatWithdraw(workspace: string, session: string, id: string, revision: number, commandId: string): Promise<unknown> {
    return this.post(this.chatUrl(workspace, session, `/interactions/${enc(id)}/withdraw`), {command_id: commandId, expected_revision: revision})
  }
  chatControl(workspace: string, session: string, body: Record<string, unknown>): Promise<unknown> {
    return this.post(this.chatUrl(workspace, session, '/control'), body)
  }
  chatRecovery(workspace: string, session: string, body?: Record<string, unknown>): Promise<RecoveryView> {
    const path = this.chatUrl(workspace, session, '/recovery')
    return body ? this.post(path, body) : this.get(path)
  }
  chatRecoveryStatus(workspace: string, session: string): Promise<RecoveryStatus> {
    return this.get(this.chatUrl(workspace, session, '/recovery/status'))
  }
  workflowRecovery(workspace: string, session: string, workflowRunId: string, body: {
    command_id: string; resolution: 'acknowledge' | 'abort' | 'quarantine' | 'resume'
    report_id: string; item_id?: string | null
  }): Promise<{report: Record<string, unknown>; disposition: string; driving: boolean}> {
    return this.post(this.chatUrl(workspace, session, `/workflow-recovery/${enc(workflowRunId)}`), body)
  }
  workspaceChanges(workspace: string, session: string, params: TaskArtifactSelectors & { cursor?: string } = {}): Promise<ChangePage> {
    return this.get(this.chatUrl(workspace, session, '/changes') + query(params))
  }
  changeCommands(workspace: string, session: string, params: TaskArtifactSelectors & {cursor?: string}): Promise<CommandEvidencePage> {
    return this.get(this.chatUrl(workspace, session, '/changes/commands') + query(params))
  }
  changeGit(workspace: string, session: string, params: TaskArtifactSelectors & {staged: string}): Promise<GitReview> {
    return this.get(this.chatUrl(workspace, session, '/changes/git') + query(params))
  }
  exportReviewedPatch(workspace: string, session: string, body: TaskArtifactSelectors & {change_ids: string[]; versions: Record<string, number>}): Promise<ReviewedPatch> {
    return this.post(this.chatUrl(workspace, session, '/changes/export'), body)
  }
  workspaceChangeDiff(workspace: string, session: string, id: string, params: TaskArtifactSelectors & { offset?: number; chain?: string } = {}): Promise<ChangeDiff> {
    return this.get(this.chatUrl(workspace, session, `/changes/${enc(id)}/diff`) + query(params))
  }
  reviewChanges(workspace: string, session: string, body: ChangeSelection & { versions: Record<string, number> }): Promise<{ reviewed: string[]; versions?: Record<string, number> }> {
    return this.post(this.chatUrl(workspace, session, '/changes/review'), body)
  }
  reconcileChanges(workspace: string, session: string, body: ChangeSelection): Promise<{reconciled: string[]}> {
    return this.post(this.chatUrl(workspace, session, '/changes/reconcile'), body)
  }
  pinChangeSnapshots(workspace: string, session: string, body: ChangeSelection): Promise<{pinned: string[]}> {
    return this.post(this.chatUrl(workspace, session, '/changes/pin'), body)
  }
  previewRestore(workspace: string, session: string, body: ChangeSelection & {hunk_ids?: string[]; versions?: Record<string, number>}): Promise<RestoreOperation> {
    return this.post(this.chatUrl(workspace, session, '/restores/preview'), body)
  }
  applyRestore(workspace: string, session: string, body: {command_id: string; preview_id: string; preview_digest: string}): Promise<RestoreOperation> {
    return this.post(this.chatUrl(workspace, session, '/restores'), body)
  }
  restoreStatus(workspace: string, session: string, id: string): Promise<RestoreOperation> {
    return this.get(this.chatUrl(workspace, session, `/restores/${enc(id)}?preview_diff=1`))
  }
  reconcileRestore(workspace: string, session: string, id: string, command_id: string): Promise<RestoreOperation> {
    return this.post(this.chatUrl(workspace, session, `/restores/${enc(id)}/reconcile`), {command_id})
  }
  taskArtifacts(workspace: string, session: string, params: TaskArtifactSelectors = {}): Promise<TaskArtifactsWire> {
    return this.get(this.chatUrl(workspace, session, '/task-artifacts') + query(params))
  }
  taskArtifactContent(workspace: string, session: string, artifact: string, params: TaskArtifactSelectors = {}): Promise<TaskArtifactContentWire> {
    return this.get(this.chatUrl(workspace, session, `/task-artifacts/${enc(artifact)}/content`) + query(params))
  }
  artifactRetention(
    artifact: string,
    action: 'pin' | 'release',
    expectedRowVersion: number,
    commandId: string,
  ): Promise<{artifact: ArtifactWire; disposition: string}> {
    return this.operationCommand(`artifacts/${enc(artifact)}/retention`, {
      action,
      expected_row_version: expectedRowVersion,
      confirmed: true,
      command_id: commandId,
    })
  }
  chatCommand(workspace: string, session: string, action: string, commandId: string, instructions = ""): Promise<{message: string}> {
    return this.post(this.chatUrl(workspace, session, '/commands'), {action, command_id: commandId, instructions})
  }
  chatSocketUrl(workspace: string, session: string): string {
    const tokenQuery = this.token === '' ? '' : `?token=${enc(this.token)}`
    return `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}${this.chatUrl(workspace, session, '/stream')}${tokenQuery}`
  }

  managementQuery<K extends keyof ManagementQueries>(kind: K, params: { scope?: string; session_id?: string; task_run_id?: string; agent_run_id?: string; model_request_id?: string; page?: number } = {}): Promise<ManagementQueries[K]> {
    return this.get(`/v1/management/${kind}${query(params)}`)
  }

  managementCommand(kind: ManagementCommand, body: Record<string, unknown>, target?: string): Promise<unknown> {
    return this.postResult(`/v1/management/${kind}${target ? `/${enc(target)}` : ''}`, body)
  }

  chatSettings(workspace: string, session: string | null): Promise<ChatSettingsView> {
    return this.get(session === null ? this.wsPath('/chat-settings', workspace) : this.chatUrl(workspace, session, '/settings'))
  }
  chatPermissions(workspace: string, session: string, params: {run_id?: string; run_cursor?: string; grant_cursor?: string; scope_cursor?: string; scope_approval_id?: string} = {}): Promise<import('./settings').ChatPermissionsView> {
    return this.get(this.chatUrl(workspace, session, '/permissions') + query(params))
  }
  revokeChatPermission(workspace: string, session: string, body: {command_id: string; kind: 'grant' | 'session_scope'; subject_id: string; expected_revision: number}): Promise<{disposition: string}> {
    return this.post(this.chatUrl(workspace, session, '/permissions'), body)
  }
  saveChatSettings(workspace: string, session: string | null, scope: 'session' | 'workspace' | 'global', settings: ChatSettings, revision: number): Promise<ChatSettingsView> {
    return this.post(session === null ? this.wsPath('/chat-settings', workspace) : this.chatUrl(workspace, session, '/settings'), {scope, settings, expected_revision: revision})
  }
  computerUseSettings(workspace: string, session: string): Promise<ComputerUseSettingsView> {
    return this.get(this.chatUrl(workspace, session, '/computer-use/settings'))
  }
  saveComputerUseSettings(workspace: string, session: string, settings: ComputerUseSettings, revision: number): Promise<ComputerUseSettingsView> {
    return this.post(this.chatUrl(workspace, session, '/computer-use/settings'), {settings, expected_revision: revision})
  }
  computerWindowCandidates(workspace: string, session: string): Promise<ComputerWindowCandidates> {
    return this.post(this.chatUrl(workspace, session, '/computer-use/candidates'), {})
  }
  selectComputerWindows(workspace: string, session: string, selection: ComputerWindowSelectionRequest): Promise<ComputerWindowSelection> {
    return this.post(this.chatUrl(workspace, session, '/computer-use/selection'), selection)
  }
  providerSettings(): Promise<ProviderSettingsView> { return this.get('/v1/providers') }
  providerControl(action: string, body: Record<string, unknown>, provider?: string): Promise<ProviderSettingsView> {
    return this.post(`/v1/providers${provider ? '/' + enc(provider) : ''}${action ? '/' + action : ''}`, body)
  }
  providerCredential(provider: string, secret: string, revision: number): Promise<{saved: boolean}> {
    return this.post(`/v1/providers/${enc(provider)}/credentials`, {secret, expected_revision: revision})
  }

  meta(): Promise<MetaWire> {
    return this.get('/v1/meta')
  }

  snapshot(): Promise<SnapshotWire> {
    return this.get('/v1/snapshot')
  }

  events(after: number, limit = 100): Promise<EventsPageWire> {
    return this.get(`/v1/events${query({ after, limit })}`)
  }

  listSessions(params: ListParams = {}): Promise<SessionsPageWire> {
    return this.get(`/v1/sessions${query(params)}`)
  }

  workspaceFileTree(path = '.', params: WorkspaceFileTreeParams = {}): Promise<WorkspaceFileTreeWire> {
    return this.get(this.wsPath(`/files/tree${query({ path, ...params })}`))
  }

  workspaceFileContent(path: string): Promise<WorkspaceFileReadWire> {
    return this.get(this.wsPath(`/files/content${query({ path })}`))
  }

  workspaceFileInfo(path: string): Promise<WorkspaceFileInfoWire> {
    return this.get(this.wsPath(`/files/info${query({ path })}`))
  }

  /**
   * 显式保存当前工作区文本。`expectedSha256` 是读取时拿到的版本，服务端据此
   * 拒绝覆盖他人写入；同一逻辑提交重放原 `commandId`，新的修改是新命令。
   */
  writeWorkspaceFile(
    path: string,
    content: string,
    expectedSha256: string,
    commandId: string,
  ): Promise<WorkspaceFileWriteWire> {
    return this.put(this.wsPath('/files/content'), { command_id: commandId, path, content, expected_sha256: expectedSha256 })
  }

  /** 面板不使用 Core 令牌时，下载可以交给浏览器原生流式处理。 */
  get tokenless(): boolean {
    return this.token === ''
  }

  /** 受控下载地址：服务端带 attachment 处置与 nosniff，浏览器负责流式与取消。 */
  workspaceFileDownloadUrl(path: string): string {
    return this.wsPath(`/files/download${query({ path, disposition: 'attachment' })}`)
  }

  taskArtifactDownloadUrl(
    workspace: string,
    session: string,
    artifactId: string,
    params: TaskArtifactSelectors = {},
  ): string {
    return `${this.chatUrl(workspace, session, `/task-artifacts/${enc(artifactId)}/download`)}${query({ ...params })}`
  }

  /** 经认证读取字节；预览对象 URL 由调用方创建并在切换/关闭时释放。 */
  async workspaceFileBytes(path: string, signal?: AbortSignal): Promise<Blob> {
    return (await this.raw(this.wsPath(`/files/download${query({ path })}`), true, signal)).blob()
  }

  async taskArtifactBytes(
    workspace: string,
    session: string,
    artifactId: string,
    params: TaskArtifactSelectors = {},
    signal?: AbortSignal,
  ): Promise<Blob> {
    return (await this.raw(this.taskArtifactDownloadUrl(workspace, session, artifactId, params), true, signal)).blob()
  }

  /** 建立一个固定内容集合的 HTML 运行预览；入口版本不符时服务端返回 409。 */
  createHtmlPreview(path: string, revision?: string): Promise<PreviewWire> {
    return this.post(this.wsPath('/previews'), revision === undefined ? { path } : { path, revision })
  }

  /**
   * 从已登记的交付快照建立历史运行预览。
   *
   * 每次都用原始 session/task 选择器重新授权；历史集合只由该交付的
   * 快照字节组成，不读取当前工作区文件。
   */
  createHtmlPreviewFromArtifact(source: {
    sessionId: string
    artifactId: string
    taskRunId?: string | null
    workflowRunId?: string | null
    nodeRunId?: string | null
  }): Promise<PreviewWire> {
    return this.post(this.wsPath('/previews'), {
      artifact_id: source.artifactId,
      session_id: source.sessionId,
      ...(source.taskRunId ? { task_run_id: source.taskRunId } : {}),
      ...(source.workflowRunId ? { workflow_run_id: source.workflowRunId } : {}),
      ...(source.nodeRunId ? { node_run_id: source.nodeRunId } : {}),
    })
  }

  /** 释放预览集合；面板切换/关闭与服务退出都会走这里。 */
  releaseHtmlPreview(previewId: string): Promise<{ released: boolean }> {
    return this.request('DELETE', this.wsPath(`/previews/${enc(previewId)}`), {})
  }

  async getSession(sessionId: string): Promise<SessionWire> {
    return (await this.get<SessionEnvelopeWire>(`/v1/sessions/${enc(sessionId)}`)).session
  }

  async getTask(taskRunId: string): Promise<TaskRunWire> {
    return (await this.get<TaskEnvelopeWire>(`/v1/tasks/${enc(taskRunId)}`)).task
  }

  async getRunView(runId: string): Promise<RunViewWire> {
    return (await this.get<RunViewEnvelopeWire>(`/v1/workflow-runs/${enc(runId)}`)).view
  }

  listWorkflowRuns(sessionId: string, after?: string) {
    return this.get<{workflow_runs: WorkflowRunWire[]; next_cursor: string | null}>(
      `/v1/workflow-runs${query({ session_id: sessionId, after, limit: 30 })}`,
    )
  }

  workflowOutput(runId: string, artifactId: string) {
    return this.get<{content:string;truncated:boolean;byte_size:number}>(`/v1/workflow-runs/${enc(runId)}/artifacts/${enc(artifactId)}/content`)
  }

  async stateDownload(name:string):Promise<Blob> {
    return (await this.fetchChecked(this.scopePath('/v1/state-downloads/' + enc(name)))).blob()
  }
  /** Authenticated binary fetch for activity preview_ref paths (asset grid). */
  async fetchBlob(path:string):Promise<Blob> {
    return (await this.fetchChecked(path)).blob()
  }
  /** Durable JSON read behind an activity's content_ref (activity-content endpoint). */
  activityContent(path:string):Promise<{content:string;truncated:boolean}> {
    return this.get(path)
  }
  operationQuery<T>(kind:string, params:Record<string,string|number|boolean|undefined>={}) { return this.get<T>(`/v1/${kind}${query(params, true)}`) }
  operationCommand<T>(kind:string, body:unknown) { return this.post<T>(`/v1/${kind}`, body) }

  mcpQuery<T>(params:Record<string,string|number|undefined>={}) {
    return this.operationQuery<T>('mcp-management', params)
  }
  mcpAction(body:Record<string,unknown>) {return this.post<{status:string;command_id?:string}>('/v1/mcp-actions',body)}
  mcpCredential(body:Record<string,unknown>) {return this.post<{saved:boolean}>('/v1/mcp-credentials',body)}
  mcpJob(id:string) {return this.get<{status:string;error?:string}>(`/v1/mcp-jobs/${enc(id)}`)}

  skillQuery<T>(kind:'catalog'|'drafts'|'usage',params:Record<string,string|number|undefined>={}) {
    return this.operationQuery<T>(`skill-management/${kind}`, params)
  }
  skillAction<T>(body:Record<string,unknown>) { return this.post<T>('/v1/skill-actions',body) }

  knowledgeQuery<T>(kind:string,params:Record<string,string|number|boolean|undefined>={}) {
    return this.operationQuery<T>(`knowledge-management/${enc(kind)}`, params)
  }
  knowledgeCommand(kind:'learning'|'inbox',body:Record<string,unknown>) {
    return this.post<{status:string;command_id?:string}>(`/v1/knowledge-commands/${kind}`,body)
  }
  knowledgeJob(commandId:string) {
    return this.get<{status:string;result?:unknown;error?:string}>(`/v1/knowledge-jobs/${enc(commandId)}`)
  }

  async getNodeView(runId: string, nodeRunId: string): Promise<NodeViewWire> {
    return (await this.get<NodeViewEnvelopeWire>(`/v1/workflow-runs/${enc(runId)}/nodes/${enc(nodeRunId)}`)).view
  }

  async listApprovals(pendingOnly = true): Promise<ApprovalWire[]> {
    return (await this.get<ApprovalsListWire>(`/v1/approvals${query({ pending: pendingOnly ? 'true' : 'false' })}`)).approvals
  }

  async getAgentRun(agentRunId: string): Promise<AgentRunObservationWire> {
    return (await this.get<AgentRunEnvelopeWire>(`/v1/agent-runs/${enc(agentRunId)}`)).observation
  }

  async listAgentDefinitions(after?:string): Promise<AgentDefinitionViewWire[]> {
    return (await this.get<{ agent_definitions: AgentDefinitionViewWire[] }>(`/v1/catalog/agent-definitions${query({limit:100,after})}`)).agent_definitions
  }

  async getAgentVersion(versionId: string): Promise<AgentDefinitionVersionWire> {
    return (await this.get<{ agent_version: { version: AgentDefinitionVersionWire } }>(`/v1/catalog/agent-versions/${enc(versionId)}`)).agent_version.version
  }

  async listWorkflowDefinitions(after?:string): Promise<WorkflowDefinitionViewWire[]> {
    return (await this.get<{ workflow_definitions: WorkflowDefinitionViewWire[] }>(`/v1/catalog/workflow-definitions${query({limit:100,after})}`)).workflow_definitions
  }

  async getWorkflowDefinition(definitionId: string): Promise<WorkflowDefinitionViewWire> {
    return (await this.get<{ workflow_definition: WorkflowDefinitionViewWire }>(`/v1/catalog/workflow-definitions/${enc(definitionId)}`)).workflow_definition
  }

  async listWorkflowDrafts(after?:string): Promise<WorkflowDraftViewWire[]> {
    return (await this.get<{ workflow_drafts: WorkflowDraftViewWire[] }>(`/v1/workflow-drafts${query({limit:100,after})}`)).workflow_drafts
  }

  async getWorkflowDraft(draftId: string): Promise<WorkflowDraftViewWire> {
    return (await this.get<{ workflow_draft: WorkflowDraftViewWire }>(`/v1/workflow-drafts/${enc(draftId)}`)).workflow_draft
  }

  planWorkflow(planning: GraphPlanningRequestWire, commandId: string): Promise<TaskGraphDraftWire> {
    return this.postResult('/v1/workflow-planner', { planning, command_id: commandId })
  }

  orchestrationPolicies(): Promise<OrchestrationPoliciesWire> {
    return this.get('/v1/orchestration-policies')
  }

  putOrchestrationPolicy(policy: OrchestrationPolicyWire, expectedRevision: number, commandId: string): Promise<OrchestrationPoliciesWire> {
    return this.putResult('/v1/orchestration-policies', { policy, expected_revision: expectedRevision, command_id: commandId })
  }

  async createWorkflowDraft(
    source: WorkflowDefinitionSourceWire,
    expectedSourceRevision: number,
    commandId: string,
    draftId: string,
  ): Promise<WorkflowDraftViewWire> {
    return (await this.postResult<{ workflow_draft: WorkflowDraftViewWire }>('/v1/workflow-drafts', {
      command_id: commandId, draft_id: draftId, source, expected_source_revision: expectedSourceRevision,
    })).workflow_draft
  }

  async updateWorkflowDraft(
    draftId: string,
    source: WorkflowDefinitionSourceWire,
    expectedRowVersion: number,
    commandId: string,
  ): Promise<WorkflowDraftViewWire> {
    return (await this.putResult<{ workflow_draft: WorkflowDraftViewWire }>(`/v1/workflow-drafts/${enc(draftId)}`, {
      command_id: commandId, source, expected_row_version: expectedRowVersion,
    })).workflow_draft
  }

  freezeWorkflowDraft(
    draftId: string,
    expectedRowVersion: number,
    commandId: string,
  ): Promise<{ workflow_draft: WorkflowDraftViewWire; workflow_revision: Record<string, unknown> }> {
    return this.postResult(`/v1/workflow-drafts/${enc(draftId)}/freeze`, {
      command_id: commandId, expected_row_version: expectedRowVersion,
    })
  }

  async createAgentDefinition(
    source: AgentDefinitionSourceWire,
    expectedSourceRevision: number,
    commandId: string,
  ): Promise<AgentDefinitionViewWire> {
    return (await this.postResult<{ agent_definition: AgentDefinitionViewWire }>('/v1/agent-definitions', {
      command_id: commandId, source, expected_source_revision: expectedSourceRevision,
    })).agent_definition
  }

  async updateAgentDefinition(
    definitionId: string,
    source: AgentDefinitionSourceWire,
    expectedSourceRevision: number,
    commandId: string,
  ): Promise<AgentDefinitionViewWire> {
    return (await this.putResult<{ agent_definition: AgentDefinitionViewWire }>(`/v1/agent-definitions/${enc(definitionId)}`, {
      command_id: commandId, source, expected_source_revision: expectedSourceRevision,
    })).agent_definition
  }

  async publishAgentDefinition(
    definitionId: string,
    expectedHeadRevision: number,
    commandId: string,
  ): Promise<AgentDefinitionViewWire> {
    return (await this.postResult<{ agent_definition: AgentDefinitionViewWire }>(`/v1/agent-definitions/${enc(definitionId)}/publish`, {
      command_id: commandId, expected_head_revision: expectedHeadRevision,
    })).agent_definition
  }

  toolCatalog() {
    return this.get<{ tools: ToolCatalogWire[] }>('/v1/catalog/tools')
  }

  async editorCatalogs(): Promise<{
    providers: ProviderCatalogWire[]
    active_model: { provider_id: string; model_id: string } | null
    skills: SkillCatalogWire[]
    tools: ToolCatalogWire[]
    contracts: ArtifactContractCatalogWire[]
  }> {
    const [providers, skills, tools, contracts] = await Promise.all([
      this.get<{ providers: ProviderCatalogWire[]; active_model: ModelRefWire | null }>('/v1/catalog/providers'),
      this.get<{ skills: SkillCatalogWire[] }>('/v1/catalog/skills?limit=100'),
      this.toolCatalog(),
      this.get<{ contracts: ArtifactContractCatalogWire[] }>('/v1/catalog/artifact-contracts'),
    ])
    return {
      providers: providers.providers,
      active_model: providers.active_model,
      skills: skills.skills,
      tools: tools.tools,
      contracts: contracts.contracts,
    }
  }

  // Run control ------------------------------------------------------------
  // The same commands the CLI invokes; `commandId` makes retries idempotent.

  pauseRun(runId: string, commandId: string, expectedVersion?: number): Promise<RunControlResultWire> {
    return this.postResult(`/v1/workflow-runs/${enc(runId)}/pause`, { command_id: commandId, expected_row_version: expectedVersion })
  }

  resumeRun(runId: string, commandId: string, expectedVersion?: number): Promise<RunControlResultWire> {
    return this.resumeWithSteeringConfirmation(expectedVersion, discard =>
      this.postResult<RunControlResultWire>(`/v1/workflow-runs/${enc(runId)}/resume`, {
        command_id: commandId, expected_row_version: expectedVersion, drive: true,
        ...(discard ? {discard_blocked_steering: true} : {}),
      }))
  }

  private async resumeWithSteeringConfirmation<T>(
    version: number | undefined, send: (discard: boolean) => Promise<T>,
  ): Promise<T> {
    try {
      return await send(false)
    } catch (error) {
      const count = error instanceof ApiError && error.status === 409
        ? error.details?.blocked_steering_count : null
      if (version === undefined || typeof count !== 'number' || count < 1 ||
          !Number.isSafeInteger(count) || typeof window === 'undefined' ||
          !window.confirm(`上下文预算不足。撤回超限节点的 ${count} 条待处理纠偏并继续？取消将保留纠偏和暂停状态。`)) {
        throw error
      }
      return send(true)
    }
  }

  cancelRun(runId: string, commandId: string, expectedVersion?: number): Promise<RunControlResultWire> {
    return this.postResult(`/v1/workflow-runs/${enc(runId)}/cancel`, { command_id: commandId, expected_row_version: expectedVersion })
  }

  rerunRun(runId: string, full: boolean, commandId: string, correction?: {origin_session_id:string; task_run_id:string; expected_row_version:number; instructions:string}): Promise<RerunResultWire> {
    return this.postResult(`/v1/workflow-runs/${enc(runId)}/rerun`, { command_id: commandId, full, correction })
  }

  async listReplans(runId: string): Promise<ReplanViewWire[]> {
    return (await this.get<{ proposals: ReplanViewWire[] }>(`/v1/workflow-runs/${enc(runId)}/replans`)).proposals
  }

  processReplans(runId:string,commandId:string) {
    return this.post(`/v1/workflow-runs/${enc(runId)}/replans/process`,{command_id:commandId})
  }

  decideReplan(proposalId: string, approved: boolean, expectedRowVersion: number, commandId: string): Promise<ReplanViewWire> {
    return this.postResult(`/v1/replans/${enc(proposalId)}/decide`, {
      approved, expected_row_version: expectedRowVersion, command_id: commandId,
    })
  }

  validatePatch(patch: FutureGraphPatchWire): Promise<PatchValidationWire> {
    return this.postResult('/v1/patches/validate', { patch })
  }

  applyPatch(patch: FutureGraphPatchWire, commandId: string): Promise<PatchApplyResultWire> {
    return this.postResult('/v1/patches/apply', { command_id: commandId, patch })
  }

  resolveApproval(
    approvalId: string,
    decision: ApprovalDecisionWire,
    commandId: string,
  ): Promise<ApprovalResolveResultWire> {
    return this.postResult(`/v1/approvals/${enc(approvalId)}/resolve`, {
      command_id: commandId, decision,
    })
  }

  async acceptTask(taskRunId: string, expectedRowVersion: number, commandId: string): Promise<TaskRunWire> {
    return (await this.postResult<{ task: TaskRunWire }>(`/v1/tasks/${enc(taskRunId)}/accept`, {
      command_id: commandId, expected_row_version: expectedRowVersion,
    })).task
  }

  async resumeTask(taskRunId: string, expectedRowVersion: number, commandId: string): Promise<TaskRunWire> {
    return (await this.postResult<{ task: TaskRunWire }>(`/v1/tasks/${enc(taskRunId)}/resume`, {
      command_id: commandId, expected_row_version: expectedRowVersion,
    })).task
  }

  workflowOperations(workspace: string, session: string, before: string) {
    return this.get<{operations: WorkflowOperation[]; next_cursor: string | null}>(
      this.chatUrl(workspace, session, '/workflow-operations?before=' + enc(before)),
    )
  }

  workflowOperationDetails(workspace: string, session: string, ids: string[]) {
    const params = new URLSearchParams(ids.map(id => ['operation_id', id]))
    return this.get<{operations: WorkflowOperation[]}>(
      this.chatUrl(workspace, session, '/workflow-operations?' + params),
    )
  }

  decideWorkflowOperation(workspace: string, session: string, operation: WorkflowOperation, choice: 'confirm' | 'reject') {
    return this.post<{ operation: WorkflowOperation }>(
      this.chatUrl(workspace, session, `/workflow-operations/${enc(operation.command_id)}?include_run=1`),
      { expected_revision: operation.revision, choice },
    )
  }

  controlWorkflowRun(workspace: string, session: string, run: { workflow_run_id: string; row_version: number }, action: WorkflowRunAction, commandId: string) {
    const send = (discard: boolean) => this.post<{ result: RunControlResultWire }>(
      this.chatUrl(workspace, session, '/workflow-operations'),
      { workflow_run_id: run.workflow_run_id, expected_row_version: run.row_version, action, command_id: commandId,
        ...(discard ? {discard_blocked_steering: true} : {}) },
    )
    return action === 'resume' ? this.resumeWithSteeringConfirmation(run.row_version, send) : send(false)
  }

  chatWorkflows(workspace:string,session:string,before?:string):Promise<{items:WorkflowCardView[];next_cursor:string|null}> {return this.get(this.chatUrl(workspace,session,'/workflow-interactions')+(before?`?before=${enc(before)}`:''))}
  taskPlanView(workspace:string,session:string):Promise<TaskPlanViewWire> {return this.get(this.chatUrl(workspace,session,'/task-plan?view=workbench'))}
  taskPlanSummary(workspace:string,session:string):Promise<{revision: string}> {return this.get(this.chatUrl(workspace,session,'/task-plan/summary'))}
  taskPlanOperation(workspace:string,session:string,id:string):Promise<PlanningOperationWire> {return this.get(this.chatUrl(workspace,session,`/task-plan/operations/${enc(id)}`))}
  taskPlanDraftDetail(workspace: string, session: string, draftId: string): Promise<import('./types').TaskPlanDraftDetailWire> {
    return this.get(this.chatUrl(workspace, session, '/task-plan/drafts/' + enc(draftId)))
  }
  taskPlanGenerate(workspace:string,session:string,request:PlanWorkflowRequestWire):Promise<PlanningOperationWire> {return this.post(this.chatUrl(workspace,session,'/task-plan'),request)}
  taskPlanCommand(workspace:string,session:string,id:string):Promise<PlanningOperationWire> {return this.get(this.chatUrl(workspace,session,'/task-plan/commands/'+enc(id)))}
  async taskPlanDiscard(workspace:string,session:string,id:string):Promise<PlanningOperationWire | null> {
    return (await this.post<{operation: PlanningOperationWire | null}>(this.chatUrl(workspace,session,`/task-plan/commands/${enc(id)}/discard`), {})).operation
  }
  taskPlanCancel(workspace:string,session:string,operationId:string):Promise<PlanningOperationWire> {return this.post(this.chatUrl(workspace,session,`/task-plan/operations/${enc(operationId)}`),{})}
  taskPlanEdit(workspace:string,session:string,body:EditPlanRequestWire):Promise<PlanningOperationWire> {return this.post(this.chatUrl(workspace,session,'/task-plan/edit'),body)}
  taskPlanNodeEdit(workspace:string,session:string,body:PlanNodeEditWire):Promise<PlanningOperationWire> {return this.post(this.chatUrl(workspace,session,'/task-plan/nodes'),body)}
  taskPlanStart(workspace:string,session:string,body:StartWorkflowPlanRequestWire):Promise<{run:WorkflowRunWire;receipt:Record<string,unknown>;replayed:boolean}> {return this.post(this.chatUrl(workspace,session,'/task-plan/start'),body)}
  taskPlanPause(workspace:string,session:string,body:TaskPlanRunCommandWire):Promise<{run:TaskPlanViewWire['run'];replayed:boolean;receipt:Record<string,unknown>}> {return this.post(this.chatUrl(workspace,session,'/task-plan/pause'),body)}
  taskPlanChange(workspace:string,session:string,body:TaskPlanRunCommandWire & {origin_interaction_id:string;action_source:'button'|'chat_command'}):Promise<{run:TaskPlanViewWire['run'];binding:TaskPlanViewWire['binding'];replayed:boolean;receipt:Record<string,unknown>}> {return this.post(this.chatUrl(workspace,session,'/task-plan/change'),body)}
  taskPlanApplyChange(workspace:string,session:string,body:{command_id:string;session_id:string;decision:'accept_change'|'save_candidate'|'reject_change';action_source:'button'|'chat_command';interaction_id:string;candidate_digest:string;expected_parent_row_version:number}):Promise<{run:TaskPlanViewWire['run'];child:TaskPlanViewWire['run'];decision:string;replayed:boolean;receipt:Record<string,unknown>}> {return this.post(this.chatUrl(workspace,session,'/task-plan/apply-change'),body)}
  taskPlanResume(workspace:string,session:string,body:TaskPlanRunCommandWire):Promise<{run:TaskPlanViewWire['run'];replayed:boolean;receipt:Record<string,unknown>}> {return this.post(this.chatUrl(workspace,session,'/task-plan/resume'),body)}
  taskPlanRepair(workspace:string,session:string,body:TaskPlanRunCommandWire & {origin_interaction_id:string;action_source:'button'|'chat_command'}):Promise<{run:TaskPlanViewWire['run'];binding:TaskPlanViewWire['binding'];replayed:boolean;receipt:Record<string,unknown>}> {return this.post(this.chatUrl(workspace,session,'/task-plan/repair'),body)}
  taskPlanEvents(workspace:string,session:string,after:number):Promise<Array<{sequence:number} & Record<string,unknown>>> {return this.get(this.chatUrl(workspace,session,`/task-plan/events?after=${after}`))}
  /** Coordinator wiring of the frozen chat-turn pause endpoint (contract §7). */
  chatGuiPause(workspace:string,session:string,body:import('./contracts').GuiPauseRequest):Promise<{lifecycle:string;control_generation:number;command_id:string;cancelled:boolean}> {return this.post(this.chatUrl(workspace,session,'/pause'),body)}
  agentPresets(workspace:string):Promise<AgentPresetCatalogWire> {return this.get(this.wsPath('/agent-presets', workspace))}
  putAgentPreset(workspace:string,definitionId:string,body:{command_id:string;definition_id:string;preference:{definition_id:string;model?:ModelRefWire|null;generation?:SelectionChoiceWire|null};expected_revision:number}):Promise<{definition_id:string;revision:number;preference:{model?:ModelRefWire|null;generation?:SelectionChoiceWire|null}|null;receipt:Record<string,unknown>}> {return this.put(this.wsPath(`/agent-presets/${enc(definitionId)}`, workspace),body)}
  quickSaveAgent(body:{command_id:string;name:string;purpose?:string;prompt:string;base_definition_id?:string;save_as?:boolean;tools?:'all'|string[];model?:ModelRefWire|null;generation?:SelectionChoiceWire|null;expected_source_revision?:number;expected_head_revision?:number}):Promise<{definition_id:string;available_version_id:string|null;enabled:boolean;agent_definition:AgentDefinitionViewWire}> {return this.post('/v1/agent-definitions/quick-save',body)}
  definitionAction(kind:'agent'|'workflow',id:string,body:unknown):Promise<Record<string,unknown>> {return this.post(`/v1/definition-actions/${kind}/${enc(id)}`,body)}
  writeWorkflowSource(source:WorkflowDefinitionSourceWire,revision:number,key:string,create=false):Promise<unknown> {const path='/v1/workflow-definitions'+(create?'':`/${enc(source.workflow_definition_id)}`);const body={source,expected_source_revision:revision,command_id:key};return create?this.post(path,body):this.put(path,body)}
  cloneAttachment(workspace:string,source:string,target:string,id:string,key:string):Promise<AttachmentWire> {return this.post(attachmentPath(workspace,id)+'/clone',{source_session:source,target_session:target,command_id:key})}
  reserveAttachment(workspace:string, body:unknown):Promise<AttachmentWire> {return this.post(attachmentPath(workspace),body)}
  attachment(workspace:string,session:string,id:string):Promise<AttachmentWire> {return this.get(attachmentPath(workspace,id)+`?session_id=${enc(session)}`)}
  releaseAttachment(workspace:string,session:string,row:AttachmentWire):Promise<AttachmentWire> {return this.post(attachmentPath(workspace,row.attachment_id)+'/release',{session_id:session,expected_revision:row.revision,command_id:`cmd_release_${row.attachment_id}_${row.revision}`})}
  referenceAttachment(workspace:string,session:string,path:string,key:string):Promise<AttachmentWire> {return this.post(attachmentPath(workspace)+'/reference',{session_id:session,path,command_id:key})}
  searchAttachmentFiles(workspace:string,text:string):Promise<FileSearch> {return this.get(this.wsPath(`/files/search?query=${enc(text)}`, workspace))}
  attachmentContentUrl(workspace:string,session:string,id:string,artifact:string):string {return `${this.baseUrl}${attachmentPath(workspace,id)}/content?session_id=${enc(session)}&artifact_id=${enc(artifact)}`}
  async attachmentText(workspace:string,session:string,id:string,artifact:string):Promise<string> {
    return (await this.fetchChecked(this.attachmentContentUrl(workspace,session,id,artifact), undefined, true)).text()
  }
  async uploadAttachment(workspace:string,session:string,row:AttachmentWire,file:File,media:string):Promise<AttachmentWire> {
    const response = await this.fetchChecked(
      `${this.baseUrl}${attachmentPath(workspace,row.attachment_id)}/content?session_id=${enc(session)}&revision=${row.revision}`,
      { method: 'PUT', headers: { ...this.authHeaders(), 'content-type': media }, body: file },
      true,
    )
    return parseJsonResponse<AttachmentWire>(response)
  }

  private get<T>(path: string, scoped = true): Promise<T> {
    return this.request('GET', path, undefined, scoped)
  }

  private post<T>(path: string, body: unknown): Promise<T> {
    return this.request('POST', path, body)
  }

  private put<T>(path: string, body: unknown): Promise<T> {
    return this.request('PUT', path, body)
  }

  private async postResult<T>(path: string, body: unknown): Promise<T> {
    return (await this.post<{ result: T }>(path, body)).result
  }

  private async putResult<T>(path: string, body: unknown): Promise<T> {
    return (await this.put<{ result: T }>(path, body)).result
  }

  private async fetchChecked(urlOrPath: string, init: RequestInit = {}, rawUrl = false): Promise<Response> {
    const response = await this.fetchImpl(rawUrl ? urlOrPath : `${this.baseUrl}${urlOrPath}`, {
      ...init,
      headers: init.headers ?? this.authHeaders(),
    })
    if (!response.ok) throw await toApiError(response)
    return response
  }

  /** 原始响应：JSON 与字节出口共用同一处认证、错误映射与作用域规则。 */
  private raw(path: string, scoped = true, signal?: AbortSignal): Promise<Response> {
    return this.safeFetch(`${this.baseUrl}${scoped ? this.scopePath(path) : path}`, {
      method: 'GET',
      headers: { ...this.authHeaders(), accept: '*/*' },
      ...(signal === undefined ? {} : { signal }),
    })
  }

  private async safeFetch(url: string, init: RequestInit): Promise<Response> {
    let response: Response
    try {
      response = await this.fetchImpl(url, init)
    } catch (error) {
      throw new ApiError(0, isTimeout(error) ? 'timeout' : 'network_error', error instanceof Error ? error.message : 'network request failed')
    }
    if (!response.ok) throw await toApiError(response)
    return response
  }

  private async request<T>(method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE', path: string, body?: unknown, scoped = true): Promise<T> {
    const response = await this.safeFetch(`${this.baseUrl}${scoped ? this.scopePath(path) : path}`, {
      method,
      headers: {
        ...this.authHeaders(),
        accept: 'application/json',
        ...(body === undefined ? {} : { 'content-type': 'application/json' }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    return parseJsonResponse<T>(response)
  }
}

async function parseJsonResponse<T>(response: Response): Promise<T> {
  try {
    return (await response.json()) as T
  } catch {
    throw new ApiError(response.status, 'invalid_response', '服务端响应损坏或格式无效')
  }
}

async function toApiError(response: Response): Promise<ApiError> {
  let code = 'unknown'
  let message = `request failed with HTTP ${response.status}`
  let diagnostics: WorkflowDraftDiagnosticWire[] = []
  let admissionRejected = false
  let detail: ApiErrorDetail | null = null
  let details: Record<string, unknown> | null = null
  try {
    const body: unknown = await response.json()
    if (body !== null && typeof body === 'object' && 'error' in body) {
      const error = (body as { error: unknown }).error
      if (error !== null && typeof error === 'object') {
        const {
          code: bodyCode,
          message: bodyMessage,
          diagnostics: bodyDiagnostics,
          admission,
          model_id: modelId,
          http_status: httpStatus,
          details: bodyDetails,
        } = error as {
          code?: unknown
          message?: unknown
          diagnostics?: unknown
          admission?: unknown
          model_id?: unknown
          http_status?: unknown
          details?: unknown
        }
        admissionRejected = admission === 'rejected'
        if (typeof bodyCode === 'string') code = bodyCode
        if (typeof bodyMessage === 'string') message = bodyMessage
        if (Array.isArray(bodyDiagnostics)) {
          diagnostics = bodyDiagnostics.filter(isWorkflowDraftDiagnostic)
        }
        if ((typeof modelId === 'string' && modelId) || typeof httpStatus === 'number') {
          detail = {
            ...(typeof modelId === 'string' && modelId ? { modelId } : {}),
            ...(typeof httpStatus === 'number' ? { httpStatus } : {}),
          }
        }
        if (bodyDetails !== null && typeof bodyDetails === 'object' && !Array.isArray(bodyDetails)) {
          details = bodyDetails as Record<string, unknown>
        }
      }
    }
  } catch {
    // Non-JSON error body; keep the status-derived defaults.
  }
  const retryAfter = response.headers.get('retry-after')
  const retryAfterSeconds = retryAfter === null ? null : Number(retryAfter)
  return new ApiError(
    response.status,
    code,
    message,
    retryAfterSeconds !== null && Number.isFinite(retryAfterSeconds) ? retryAfterSeconds : null,
    diagnostics,
    admissionRejected,
    detail,
    details,
  )
}

function isWorkflowDraftDiagnostic(value: unknown): value is WorkflowDraftDiagnosticWire {
  if (value === null || typeof value !== 'object') return false
  const item = value as Record<string, unknown>
  return (
    (item.severity === 'error' || item.severity === 'warning') &&
    typeof item.code === 'string' &&
    typeof item.message === 'string' &&
    (item.node_id === null || typeof item.node_id === 'string') &&
    (item.edge_id === null || typeof item.edge_id === 'string')
  )
}

function query(params: Record<string, string | number | boolean | undefined>, skipEmpty = false): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && (!skipEmpty || value !== '')) search.set(key, String(value))
  }
  const text = search.toString()
  return text === '' ? '' : `?${text}`
}
