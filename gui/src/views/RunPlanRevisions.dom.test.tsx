// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ApiClient } from '../api/client'
import type { ReplanViewWire, WorkflowRunWire } from '../api/types'
import { RunPlanRevisions } from './workflow/RunPlanRevisions'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

function makeRun(overrides: Partial<WorkflowRunWire> = {}): WorkflowRunWire {
  return {
    workflow_run_id: 'wrun_alpha',
    workflow_revision_id: 'wrev_alpha',
    root_task_run_id: 'task_alpha',
    status: 'completed',
    row_version: 4,
    started_at: '2026-12-04T10:00:00Z',
    completed_at: '2026-12-04T10:01:00Z',
    budget_snapshot: {
      max_agent_generation_requests: null,
      default_node_max_agent_generation_requests: null,
      admission_timeout_seconds: null,
      max_concurrency: 1,
    },
    admission_deadline_at: null,
    input_artifacts: [],
    result_status: 'succeeded',
    pending_terminal_intent: null,
    pause_requested: false,
    run_relation: 'initial',
    lineage_budget_root_run_id: null,
    parent_run_id: null,
    superseded_reason: null,
    ...overrides,
  }
}

function makeReplanView(
  proposalId: string,
  run: WorkflowRunWire,
  overrides: Partial<ReplanViewWire['proposal']> = {},
): ReplanViewWire {
  return {
    proposal: {
      proposal_id: proposalId,
      workspace_id: 'ws_test',
      workflow_run_id: run.workflow_run_id,
      patch: {
        workflow_patch_id: `wpatch_${proposalId}`,
        workspace_id: 'ws_test',
        parent_run_id: run.workflow_run_id,
        base_workflow_revision_id: run.workflow_revision_id,
        expected_parent_row_version: run.row_version,
        source: {},
        requested_by: 'replan_coordinator',
        request_kind: 'approved_proposal',
      },
      signal_ids: ['rsig_1'],
      status: 'pending',
      risk_level: 'elevated',
      risk_reasons: ['cap_or_deadline_relaxed'],
      disposition_reason: 'approval_required',
      policy_id: 'default',
      policy_revision: 1,
      auto_applied: false,
      child_run_id: null,
      decided_by: null,
      decided_at: null,
      row_version: 1,
      created_at: '2026-12-04T10:00:30Z',
      ...overrides,
    },
    before: { name: 'Before plan' },
    after: { name: 'After plan' },
    diff: { changed_node_ids: ['review'], added_node_ids: [], removed_node_ids: [] },
  } as unknown as ReplanViewWire
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function flushMicrotasks(times = 4): Promise<void> {
  for (let i = 0; i < times; i += 1) {
    await Promise.resolve()
  }
}

function openDetails(container: HTMLElement): void {
  const details = container.querySelector('details')
  expect(details).not.toBeNull()
  details!.open = true
  fireEvent(details!, new Event('toggle'))
}

function closeDetails(container: HTMLElement): void {
  const details = container.querySelector('details')
  expect(details).not.toBeNull()
  details!.open = false
  fireEvent(details!, new Event('toggle'))
}

describe('RunPlanRevisions on-demand loading and request lifecycle', () => {
  it('makes zero periodic GETs while closed, hidden, or idle after opening a terminal run', async () => {
    vi.useFakeTimers()
    const run = makeRun({ workflow_run_id: 'wrun_done', status: 'completed' })
    const historical = makeReplanView('rprop_hist', run, {
      status: 'applied',
      auto_applied: true,
      disposition_reason: 'low_risk_policy',
      child_run_id: 'wrun_child',
    })
    const listReplans = vi.fn(async () => [historical])
    const client = {
      listReplans,
      processReplans: vi.fn(async () => ({})),
      decideReplan: vi.fn(),
    } as unknown as ApiClient

    // 1. Closed (collapsed) on active terminal run: zero GETs even after 30s.
    const { container, rerender } = render(<RunPlanRevisions client={client} run={run} active={true} />)
    await act(async () => {
      vi.advanceTimersByTime(30_000)
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledTimes(0)

    // 2. Hidden (active=false) even after expanding: zero GETs over 30s.
    rerender(<RunPlanRevisions client={client} run={run} active={false} />)
    await act(async () => {
      openDetails(container)
      vi.advanceTimersByTime(30_000)
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledTimes(0)

    // 3. Becoming visible while expanded loads historical proposals exactly once.
    rerender(<RunPlanRevisions client={client} run={run} active={true} />)
    await act(async () => {
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledTimes(1)
    expect(listReplans).toHaveBeenCalledWith('wrun_done')
    expect(screen.getByText(/rprop_hist/)).toBeTruthy()
    expect(screen.getByText(/wrun_child/)).toBeTruthy()

    // 4. Staying open on a terminal idle run makes zero periodic GETs over 60s.
    await act(async () => {
      vi.advanceTimersByTime(60_000)
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledTimes(1)

    // 5. Closing again makes zero GETs over another 30s.
    await act(async () => {
      closeDetails(container)
      vi.advanceTimersByTime(30_000)
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledTimes(1)
  })

  it('refreshes on explicit check-updates and after deciding a proposal', async () => {
    const run = makeRun({ workflow_run_id: 'wrun_paused', status: 'paused', row_version: 5 })
    const pending = makeReplanView('rprop_pending', run, { status: 'pending', row_version: 2 })
    const rejected = makeReplanView('rprop_pending', run, {
      status: 'rejected',
      disposition_reason: 'user_rejected',
      decided_by: 'user',
      decided_at: '2026-12-04T10:02:00Z',
      row_version: 3,
    })

    const listReplans = vi
      .fn<ApiClient['listReplans']>()
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([pending])
      .mockResolvedValueOnce([rejected])
    const processReplans = vi.fn<ApiClient['processReplans']>(async () => ({
      result: { proposals: [pending] },
    }))
    const decideReplan = vi.fn(async () => rejected)
    const client = { listReplans, processReplans, decideReplan } as unknown as ApiClient

    const { container } = render(<RunPlanRevisions client={client} run={run} active={true} />)
    expect(listReplans).toHaveBeenCalledTimes(0)

    // Explicit open loads current history once.
    await act(async () => {
      openDetails(container)
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledTimes(1)

    // Explicit "检查更新" triggers processReplans then refreshes listReplans.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '检查更新' }))
      await flushMicrotasks()
    })
    expect(processReplans).toHaveBeenCalledTimes(1)
    expect(processReplans.mock.calls[0]?.[0]).toBe('wrun_paused')
    expect(String(processReplans.mock.calls[0]?.[1])).toMatch(/^cmd_/)
    expect(listReplans).toHaveBeenCalledTimes(2)
    expect(screen.getByText(/rprop_pending/)).toBeTruthy()

    // Deciding a proposal calls decideReplan and then refreshes listReplans.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '拒绝' }))
      await flushMicrotasks()
    })
    expect(decideReplan).toHaveBeenCalledTimes(1)
    expect(decideReplan).toHaveBeenCalledWith('rprop_pending', false, 2, expect.stringMatching(/^cmd_/))
    expect(listReplans).toHaveBeenCalledTimes(3)
    expect(screen.getByRole('heading', { name: /已拒绝/ })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '拒绝' })).toBeNull()
  })

  it('prevents late responses from an old run from overwriting the newly selected run', async () => {
    const runA = makeRun({ workflow_run_id: 'wrun_a', status: 'paused', row_version: 2 })
    const runB = makeRun({ workflow_run_id: 'wrun_b', status: 'completed', row_version: 9 })
    const viewA = makeReplanView('rprop_from_a', runA)
    const viewB = makeReplanView('rprop_from_b', runB, { status: 'applied', auto_applied: true })

    const loadA = deferred<ReplanViewWire[]>()
    const loadB = deferred<ReplanViewWire[]>()
    const processA = deferred<unknown>()

    const listReplans = vi.fn((runId: string) => {
      if (runId === 'wrun_a') return loadA.promise
      return loadB.promise
    })
    const processReplans = vi.fn(() => processA.promise)
    const client = {
      listReplans,
      processReplans,
      decideReplan: vi.fn(),
    } as unknown as ApiClient

    const { container, rerender } = render(<RunPlanRevisions client={client} run={runA} active={true} />)

    // Open panel on runA -> starts loadA, then click "检查更新" -> starts processA.
    await act(async () => {
      openDetails(container)
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledWith('wrun_a')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '检查更新' }))
      await flushMicrotasks()
    })
    expect(processReplans).toHaveBeenCalledTimes(1)

    // Switch to runB before runA's requests finish.
    rerender(<RunPlanRevisions client={client} run={runB} active={true} />)
    await act(async () => {
      await flushMicrotasks()
    })
    expect(listReplans).toHaveBeenCalledWith('wrun_b')

    // runB resolves first and renders its proposal.
    await act(async () => {
      loadB.resolve([viewB])
      await flushMicrotasks()
    })
    expect(screen.getByText(/rprop_from_b/)).toBeTruthy()

    // Now runA's loadA and processA resolve LATE -> neither may overwrite runB or fetch runA again.
    const callsBeforeLate = listReplans.mock.calls.length
    await act(async () => {
      loadA.resolve([viewA])
      processA.resolve({ result: { proposals: [viewA] } })
      await flushMicrotasks(6)
    })
    expect(listReplans).toHaveBeenCalledTimes(callsBeforeLate)
    expect(screen.getByText(/rprop_from_b/)).toBeTruthy()
    expect(screen.queryByText(/rprop_from_a/)).toBeNull()
    expect((screen.getByRole('button', { name: '检查更新' }) as HTMLButtonElement).disabled).toBe(false)
  })

  it('ignores a late decideReplan response after switching runs', async () => {
    const runA = makeRun({ workflow_run_id: 'wrun_a', status: 'paused', row_version: 2 })
    const runB = makeRun({ workflow_run_id: 'wrun_b', status: 'completed', row_version: 9 })
    const viewA = makeReplanView('rprop_decide_a', runA, { status: 'pending', row_version: 1 })
    const decidedA = makeReplanView('rprop_decide_a', runA, { status: 'rejected', row_version: 2 })
    const viewB = makeReplanView('rprop_decide_b', runB, { status: 'applied', auto_applied: true })

    const decideA = deferred<ReplanViewWire>()
    const listReplans = vi.fn(async (runId: string) => (runId === 'wrun_a' ? [viewA] : [viewB]))
    const decideReplan = vi.fn(() => decideA.promise)
    const client = {
      listReplans,
      processReplans: vi.fn(),
      decideReplan,
    } as unknown as ApiClient

    const { container, rerender } = render(<RunPlanRevisions client={client} run={runA} active={true} />)
    await act(async () => {
      openDetails(container)
      await flushMicrotasks()
    })
    expect(screen.getByText(/rprop_decide_a/)).toBeTruthy()

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '拒绝' }))
      await flushMicrotasks()
    })
    expect(decideReplan).toHaveBeenCalledTimes(1)

    rerender(<RunPlanRevisions client={client} run={runB} active={true} />)
    await act(async () => {
      await flushMicrotasks()
    })
    expect(screen.getByText(/rprop_decide_b/)).toBeTruthy()

    const listCallsBeforeLate = listReplans.mock.calls.length
    await act(async () => {
      decideA.resolve(decidedA)
      await flushMicrotasks(6)
    })
    expect(listReplans).toHaveBeenCalledTimes(listCallsBeforeLate)
    expect(screen.getByText(/rprop_decide_b/)).toBeTruthy()
    expect(screen.queryByText(/rprop_decide_a/)).toBeNull()
  })
})
