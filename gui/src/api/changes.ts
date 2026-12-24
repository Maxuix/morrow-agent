import type { TaskArtifactSelectors } from './client'

export interface FileManifest {
  exists: boolean
  sha256: string | null
  byte_size: number
  mode: number | null
  snapshot_id: string | null
}
export interface WorkspaceChange {
  change_id: string
  task_run_id: string
  tool_execution_id: string | null
  workspace_sequence: number
  path: string
  destination_path?: string | null
  source_parent_identity?: [number, number] | null
  added_lines?: number | null
  removed_lines?: number | null
  operation: string
  origin: 'tool' | 'restore'
  related_change_ids: string[]
  before: FileManifest
  after: FileManifest
  effect_state: string
  coverage: string
  omission_reason: string | null
  review_state: 'unreviewed' | 'reviewed'
  row_version: number
  restore_support: string
  restore_reason: string | null
}
export interface ChangePage {
  scope?: {task_run_id: string | null; task_ids: string[]; workflow_run_ids: string[]; node_run_ids: string[]}
  items: WorkspaceChange[]
  next_cursor: string | null
  view_digest: string
  observed_commands?: number
  uncovered_commands: number
  coverage_message: string
  empty_message: string | null
}
export interface ChangeHunk {
  hunk_id: string
  before_start: number
  before_count: number
  after_start: number
  after_count: number
  excerpt: string
}
interface DiffTextMetadata {utf8_bom: boolean; ends_with_newline: boolean}
export interface ChangeDiff {
  text_before?: DiffTextMetadata | null
  text_after?: DiffTextMetadata | null
  hunks?: ChangeHunk[]
  hunk_reason?: string | null
  before?: FileManifest
  after?: FileManifest
  chain_ids?: string[]
  change: WorkspaceChange
  diff: string
  complete: boolean
  next_offset: number | null
  restore_support: string
  restore_reason: string | null
  version_digest: string
}
export interface RestoreItem {
  change_ids: string[]
  change_id: string | null
  path: string
  destination_path?: string | null
  structure?: 'delete' | 'move' | null
  hunk_ids?: string[]
  preview_diff?: string
  preview_truncated?: boolean
  preview_unavailable?: boolean
  expected: FileManifest
  desired: FileManifest
  capture_name: string
  temporary_name: string
  state: string
  reason: string | null
}
export interface RestoreOperation {
  operation_id: string
  session_id: string
  preview_digest: string
  state: string
  items: RestoreItem[]
  expires_at: string
  apply_command_id: string | null
  selectors?: TaskArtifactSelectors
  task_run_ids?: string[]
}
export interface ChangeSelection extends TaskArtifactSelectors {
  command_id: string
  change_ids: string[]
}

export interface ObservedFileState {
  kind: 'file' | 'absent' | 'unknown'
  sha256: string | null
  byte_size: number | null
  mode: number | null
  reason: string | null
}
export interface CommandEvidence {
  tool_execution_id: string
  task_run_id: string
  state: string
  disposition: string
  started_at: string
  ended_at: string | null
  preview: string[]
  commands: {
    command_class: string
    status: string
    cwd: string
    exit_code: number | null
    duration_ms: number
    observation: {started_at: string; finished_at: string; files: {path: string; before: ObservedFileState; after: ObservedFileState}[]} | null
    validation?: {kind: string; scope: string; status: string; historical: boolean} | null
  }[]
  output_artifact_ids: string[]
  version_status: string
  coverage_message: string
}
export interface CommandEvidencePage {items: CommandEvidence[]; total: number; next_cursor: string | null}
export interface GitReview {
  status: {repository: boolean; staged_count: number; unstaged_count: number; untracked_count: number; conflict_count: number; truncated: boolean}
  diff: {staged: boolean; diff: string; truncated: boolean}
}
export interface ReviewedPatch {
  patch: string
  patch_digest: string
  historical: true
  complete: true
  message: string
  versions: {change_id: string; row_version: number; before_sha256: string | null; after_sha256: string | null}[]
}
