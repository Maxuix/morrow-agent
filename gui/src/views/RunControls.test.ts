import { describe, expect, it } from 'vitest'
import { ApiError } from '../api/client'
import {
  WORKFLOW_STATUSES,
  type RerunResultWire,
  type TaskRunStatus,
  type WorkflowRunWire,
} from '../api/types'
import {
  actionErrorMessage,
  rerunResultMessage,
  runControlActions,
} from './RunControls'

function makeRun(overrides: Partial<WorkflowRunWire> = {}): WorkflowRunWire {
  return {
    workflow_run_id: 'wrun_aaa111',
    workflow_revision_id: 'wrev_aaa',
    root_task_run_id: 'task_root',
    status: 'running',
    row_version: 1,
    started_at: null,
    completed_at: null,
    budget_snapshot: {
      max_agent_generation_requests: null,
      default_node_max_agent_generation_requests: null,
      admission_timeout_seconds: null,
      max_concurrency: 1,
    },
    admission_deadline_at: null,
    input_artifacts: [],
    result_status: null,
    pending_terminal_intent: null,
    pause_requested: false,
    run_relation: 'initial',
    lineage_budget_root_run_id: null,
    parent_run_id: null,
    superseded_reason: null,
    ...overrides,
  }
}

const ROOT_LOADED: TaskRunStatus = 'open'

describe('runControlActions', () => {
  it('allows pause for queued, running and blocked runs without a pending pause', () => {
    for (const status of WORKFLOW_STATUSES) {
      const state = runControlActions(makeRun({ status, pause_requested: false }), ROOT_LOADED)
      expect(state.pause.enabled).toBe(['queued', 'running', 'blocked'].includes(status))
      if (state.pause.enabled) {
        expect(state.pause.reason).toBeNull()
      } else {
        expect(state.pause.reason).toBeTruthy()
      }
    }
    // A durable pause request already in flight disables a second pause.
    expect(
      runControlActions(makeRun({ status: 'running', pause_requested: true }), ROOT_LOADED).pause,
    ).toEqual({ enabled: false, reason: '已请求暂停，等待落定' })
    expect(
      runControlActions(makeRun({ status: 'draining', pause_requested: true }), ROOT_LOADED).pause
        .enabled,
    ).toBe(false)
    // Paused settles the request, but the resume button owns that state.
    expect(
      runControlActions(makeRun({ status: 'paused', pause_requested: true }), ROOT_LOADED).pause
        .enabled,
    ).toBe(false)
  })

  it('resume: only a settled paused run; draining must settle first', () => {
    for (const status of WORKFLOW_STATUSES) {
      const state = runControlActions(makeRun({ status }), ROOT_LOADED)
      expect(state.resume.enabled).toBe(status === 'paused')
    }
    expect(
      runControlActions(makeRun({ status: 'draining', pause_requested: true }), ROOT_LOADED).resume
        .enabled,
    ).toBe(false)
  })

  it('allows cancel for every nonterminal state when the action projection is missing', () => {
    for (const status of WORKFLOW_STATUSES) {
      const state = runControlActions(makeRun({ status }), ROOT_LOADED)
      expect(state.cancel.enabled).toBe(!['completed', 'failed', 'cancelled', 'superseded'].includes(status))
    }
    const paused = runControlActions(makeRun({ status: 'paused' }), ROOT_LOADED)
    expect(paused.cancel.enabled).toBe(true)
    const stopping = runControlActions(makeRun({
      status: 'paused', pending_terminal_intent: 'user_cancel',
    }), ROOT_LOADED)
    expect([stopping.pause.enabled, stopping.resume.enabled, stopping.cancel.enabled]).toEqual([
      false, false, false,
    ])
  })

  it('does not reopen failed runs through resume', () => {
    expect(runControlActions(makeRun({status:'failed'}), ROOT_LOADED).resume.enabled).toBe(false)
  })

  it('retry: accepts a failed run while the root is loading', () => {
    for (const status of WORKFLOW_STATUSES) {
      const state = runControlActions(makeRun({ status }), ROOT_LOADED)
      expect(state.retry.enabled).toBe(status === 'failed')
    }
    expect(runControlActions(makeRun({ status: 'failed' }), null).retry.enabled).toBe(true)
    expect(runControlActions(makeRun({ status: 'failed' }), 'accepted').retry.enabled).toBe(false)
    const ready = runControlActions(makeRun({ status: 'failed' }), 'ready_for_acceptance')
    expect(ready.retry.enabled).toBe(true)
    expect(ready.retry.reason).toBeNull()
  })

  it('full rerun: every terminal status (failed/cancelled/completed/superseded)', () => {
    for (const status of WORKFLOW_STATUSES) {
      const state = runControlActions(makeRun({ status }), ROOT_LOADED)
      expect(state.rerun.enabled).toBe(
        status === 'failed' || status === 'cancelled' || status === 'completed' || status === 'superseded',
      )
    }
    expect(runControlActions(makeRun({ status: 'completed' }), null).rerun.enabled).toBe(true)
    expect(runControlActions(makeRun({ status: 'completed' }), 'abandoned').rerun.enabled).toBe(false)
  })
})



describe('actionErrorMessage', () => {
  it('passes ApiError messages through as-is (e.g. OCC conflicts)', () => {
    const conflict = new ApiError(409, 'workflow_collision', 'workflow row version conflict')
    expect(actionErrorMessage(conflict)).toBe('workflow row version conflict')
  })

  it('handles generic errors and unknown values', () => {
    expect(actionErrorMessage(new Error('boom'))).toBe('boom')
    expect(actionErrorMessage('plain')).toBe('plain')
  })
})

describe('rerunResultMessage', () => {
  function makeResult(overrides: Partial<RerunResultWire> = {}): RerunResultWire {
    return {
      parent: makeRun(),
      child: makeRun({ workflow_run_id: 'wrun_bbb222' }),
      full: false,
      inherited_node_ids: ['ok_node'],
      execution_node_ids: ['fail_a', 'fail_b', 'fail_c'],
      driving: true,
      ...overrides,
    }
  }

  it('confirms retry without exposing internal run identifiers', () => {
    const message = rerunResultMessage(makeResult())
    expect(message).toBe('已开始重跑失败节点。')
    expect(message).not.toContain('wrun_')
  })

  it('distinguishes the full rerun confirmation', () => {
    expect(rerunResultMessage(makeResult({ full: true }))).toBe('已开始完整重跑。')
  })
})
