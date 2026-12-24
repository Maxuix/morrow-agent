// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../../api/client'
import type { TaskArtifactsWire } from '../../api/types'
import { inspectorResources } from '../../state/inspectorResources'
import { resolveEvidenceScope, selectorParams, TaskArtifactsInspector } from './TaskArtifactsInspector'

const READY_RESOURCE = { loading: false, error: null, stale: false, lastUpdatedAt: 1_700_000_000_000 }

function makeTask(taskRunId: string, overrides: Partial<NonNullable<TaskArtifactsWire['task']>> = {}): NonNullable<TaskArtifactsWire['task']> {
  return {
    task_run_id: taskRunId,
    session_id: 'se_main',
    purpose: 'user',
    status: 'ready_for_acceptance',
    attempt: 1,
    row_version: 3,
    created_at: '2026-01-01T10:00:00+00:00',
    updated_at: '2026-01-01T10:05:00+00:00',
    accepted_at: null,
    closed_at: null,
    ...overrides,
  }
}

function makeWire(overrides: Partial<TaskArtifactsWire> = {}): TaskArtifactsWire {
  const taskRunId = overrides.task_run_id === undefined ? 'task_A' : overrides.task_run_id
  return {
    schema_version: 1,
    session_id: 'se_main',
    task_run_id: taskRunId,
    title: '任务产物',
    status: 'ready_for_acceptance',
    purpose: 'user',
    workflow_run_id: null,
    workflow_run_ids: [],
    node_run_id: null,
    task: taskRunId ? makeTask(taskRunId) : null,
    outcomes: [],
    artifacts: [],
    files: [],
    command_outputs: [],
    availability: 'empty',
    message: null,
    ...overrides,
  }
}

function expectMismatch(scope: ReturnType<typeof resolveEvidenceScope>) {
  expect(scope.verified).toBe(false)
  expect(scope.scopeLabel).toBe('范围待核对')
  expect(scope.mismatchReason).toBeTruthy()
  expect(scope.mismatchReason).toContain('不一致')
  expect(scope.disabledReason).toBe(scope.mismatchReason)
}

describe('resolveEvidenceScope', () => {
  it('blocks outer vs inner task ID conflicts in both directions when pinned', () => {
    const target = { taskRunId: 'task_A' }
    const params = selectorParams(target, 'task_A')

    const outerAInnerB = resolveEvidenceScope(
      makeWire({ task_run_id: 'task_A', task: makeTask('task_B') }),
      target,
      params,
      'se_main',
      READY_RESOURCE,
    )
    expectMismatch(outerAInnerB)

    const outerBInnerA = resolveEvidenceScope(
      makeWire({ task_run_id: 'task_B', task: makeTask('task_A') }),
      target,
      params,
      'se_main',
      READY_RESOURCE,
    )
    expectMismatch(outerBInnerA)
  })

  it('blocks partial task matches when outer or inner task is null or mismatched', () => {
    const target = { taskRunId: 'task_A' }
    const params = selectorParams(target, null)

    expectMismatch(resolveEvidenceScope(
      makeWire({ task_run_id: null, task: makeTask('task_A') }),
      target,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ task_run_id: 'task_A', task: null }),
      target,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ task_run_id: 'task_B', task: makeTask('task_B') }),
      target,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ task_run_id: null, task: null }),
      target,
      params,
      'se_main',
      READY_RESOURCE,
    ))
  })

  it('blocks partial workflow and node matches when pinned', () => {
    const wfTarget = { workflowRunId: 'wf_A' }
    const wfParams = selectorParams(wfTarget, 'task_A')

    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: 'wf_B', workflow_run_ids: ['wf_A', 'wf_B'] }),
      wfTarget,
      wfParams,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: 'wf_A', workflow_run_ids: ['wf_A', 'wf_B'] }),
      wfTarget,
      wfParams,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: 'wf_A', workflow_run_ids: [] }),
      wfTarget,
      wfParams,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: null, workflow_run_ids: ['wf_A'] }),
      wfTarget,
      wfParams,
      'se_main',
      READY_RESOURCE,
    ))

    const nodeTarget = { taskRunId: 'task_A', workflowRunId: 'wf_A', nodeRunId: 'node_A' }
    const nodeParams = selectorParams(nodeTarget, null)
    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: 'wf_A', workflow_run_ids: ['wf_A'], node_run_id: 'node_B' }),
      nodeTarget,
      nodeParams,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: 'wf_A', workflow_run_ids: ['wf_A'], node_run_id: null }),
      { nodeRunId: 'node_A' },
      selectorParams({ nodeRunId: 'node_A' }, null),
      'se_main',
      READY_RESOURCE,
    ))
  })

  it('blocks outer/inner conflicts and cross-session leaks in default mode', () => {
    const params = selectorParams(undefined, null)

    expectMismatch(resolveEvidenceScope(
      makeWire({ task_run_id: 'task_A', task: makeTask('task_B') }),
      undefined,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ task_run_id: null, task: makeTask('task_B') }),
      undefined,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ task_run_id: 'task_A', task: null }),
      undefined,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: 'wf_1', workflow_run_ids: ['wf_1', 'wf_2'] }),
      undefined,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ workflow_run_id: 'wf_1', workflow_run_ids: [] }),
      undefined,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({ session_id: 'se_other' }),
      undefined,
      params,
      'se_main',
      READY_RESOURCE,
    ))
    expectMismatch(resolveEvidenceScope(
      makeWire({
        task_run_id: 'task_leaf',
        task: makeTask('task_leaf', { purpose: 'workflow_node', session_id: 'se_other' }),
      }),
      undefined,
      params,
      'se_main',
      READY_RESOURCE,
    ))
  })

  it('allows legitimate empty sessions, cross-session root tasks, multi-run roots, and workflow nodes', () => {
    const emptyScope = resolveEvidenceScope(
      makeWire({ task_run_id: null, task: null, status: null, purpose: null }),
      undefined,
      selectorParams(undefined, null),
      'se_main',
      READY_RESOURCE,
    )
    expect(emptyScope.verified).toBe(true)
    expect(emptyScope.mismatchReason).toBeNull()
    expect(emptyScope.disabledReason).toBeNull()
    expect(emptyScope.scopeLabel).toBe('当前会话')

    const multiWorkflowRoot = resolveEvidenceScope(
      makeWire({
        session_id: 'se_origin',
        task_run_id: 'task_root',
        task: makeTask('task_root', { session_id: 'se_exec', purpose: 'user' }),
        workflow_run_id: 'wf_2',
        workflow_run_ids: ['wf_1', 'wf_2'],
        node_run_id: null,
        outcomes: [{
          outcome_id: 'out_leaf',
          task_run_id: 'task_leaf_1',
          session_id: 'se_leaf',
          version: 1,
          task_status: 'ready_for_acceptance',
          summary: '节点产物',
          trigger: 'task_completed',
          completion_basis: 'tests',
          changed_paths: [],
          side_effects: [],
          unresolved_items: [],
          feedback: [],
          artifact_refs: [],
          evidence_refs: [],
          created_at: '2026-01-01T10:05:00+00:00',
        }],
      }),
      undefined,
      selectorParams(undefined, null),
      'se_origin',
      READY_RESOURCE,
    )
    expect(multiWorkflowRoot.verified).toBe(true)
    expect(multiWorkflowRoot.mismatchReason).toBeNull()
    expect(multiWorkflowRoot.disabledReason).toBeNull()

    const singleNodeRoot = resolveEvidenceScope(
      makeWire({
        task_run_id: 'task_root',
        task: makeTask('task_root', { purpose: 'user' }),
        workflow_run_id: 'wf_1',
        workflow_run_ids: ['wf_1'],
        node_run_id: 'node_1',
      }),
      { taskRunId: 'task_root' },
      selectorParams({ taskRunId: 'task_root' }, 'task_root'),
      'se_main',
      READY_RESOURCE,
    )
    expect(singleNodeRoot.verified).toBe(true)
    expect(singleNodeRoot.disabledReason).toBeNull()

    const leafNode = resolveEvidenceScope(
      makeWire({
        session_id: 'se_leaf',
        task_run_id: 'task_leaf',
        purpose: 'workflow_node',
        task: makeTask('task_leaf', { session_id: 'se_leaf', purpose: 'workflow_node' }),
        workflow_run_id: 'wf_1',
        workflow_run_ids: ['wf_1'],
        node_run_id: 'node_1',
      }),
      { nodeRunId: 'node_1' },
      selectorParams({ nodeRunId: 'node_1' }, 'task_leaf'),
      'se_leaf',
      READY_RESOURCE,
    )
    expect(leafNode.verified).toBe(true)
    expect(leafNode.disabledReason).toBeNull()
  })
})

describe('TaskArtifactsInspector scope guard DOM regression', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    inspectorResources.clear()
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    inspectorResources.clear()
  })

  it('disables outcome acceptance and retention writes when pinned task A receives inner task B', async () => {
    const writes: string[] = []
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (url, init) => {
        const path = String(url)
        if ((init?.method ?? 'GET') !== 'GET') writes.push(path)
        return new Response(JSON.stringify(makeWire({
          task_run_id: 'task_A',
          task: makeTask('task_B'),
          availability: 'available',
          artifacts: [{
            artifact_id: 'art_1',
            kind: 'report',
            name: '报告',
            path: null,
            mime: 'text/plain',
            source: 'registered_result',
            availability: 'available',
            byte_size: 10,
            excerpt: 'ok',
            diff: null,
            diff_truncated: false,
            content_complete: true,
            content_encoding: 'utf8',
            omission_reason: null,
            retention: 'standard',
            row_version: 1,
            session_id: 'se_main',
            task_run_id: 'task_B',
            workflow_run_id: null,
            node_run_id: null,
            output_slot: null,
            provenance: [],
            created_at: '2026-01-01T10:05:00+00:00',
            updated_at: '2026-01-01T10:05:00+00:00',
          }],
        })), { status: 200, headers: { 'content-type': 'application/json' } })
      },
    })

    act(() => {
      root.render(
        createElement(TaskArtifactsInspector, {
          target: { taskRunId: 'task_A' },
          active: true,
          client,
          workspaceId: 'ws_1',
          sessionId: 'se_main',
        }),
      )
    })

    const acceptBtn = await screen.findByRole('button', { name: '接受结果' }) as HTMLButtonElement
    const resumeBtn = screen.getByRole('button', { name: '退回修正' }) as HTMLButtonElement
    const pinBtn = screen.getByRole('button', { name: '固定保留' }) as HTMLButtonElement
    await waitFor(() => expect(acceptBtn.disabled).toBe(true))
    expect(resumeBtn.disabled).toBe(true)
    expect(pinBtn.disabled).toBe(true)
    expect(screen.getByRole('alert').textContent).toContain('归属不一致')
    expect(container.textContent).toContain('范围待核对')

    await userEvent.setup().click(acceptBtn)
    await userEvent.setup().click(pinBtn)
    expect(writes).toEqual([])
  })

  it('disables writes on reverse mismatch when pinned and on outer/inner conflict in default mode', async () => {
    const writes: string[] = []
    let payload = makeWire({ task_run_id: 'task_B', task: makeTask('task_A') })
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (url, init) => {
        if ((init?.method ?? 'GET') !== 'GET') writes.push(String(url))
        return new Response(JSON.stringify(payload), { status: 200, headers: { 'content-type': 'application/json' } })
      },
    })

    act(() => {
      root.render(
        createElement(TaskArtifactsInspector, {
          target: { taskRunId: 'task_A' },
          active: true,
          client,
          workspaceId: 'ws_1',
          sessionId: 'se_main',
        }),
      )
    })

    const acceptBtn = await screen.findByRole('button', { name: '接受结果' }) as HTMLButtonElement
    await waitFor(() => expect(acceptBtn.disabled).toBe(true))
    expect(screen.getByRole('alert').textContent).toContain('归属不一致')
    await userEvent.setup().click(acceptBtn)
    expect(writes).toEqual([])

    inspectorResources.clear()
    payload = makeWire({ task_run_id: 'task_A', task: makeTask('task_B') })
    act(() => {
      root.render(
        createElement(TaskArtifactsInspector, {
          target: undefined,
          active: true,
          client,
          workspaceId: 'ws_2',
          sessionId: 'se_main',
        }),
      )
    })

    const defaultAcceptBtn = await screen.findByRole('button', { name: '接受结果' }) as HTMLButtonElement
    await waitFor(() => expect(defaultAcceptBtn.disabled).toBe(true))
    expect(screen.getByRole('alert').textContent).toContain('归属不一致')
    await userEvent.setup().click(defaultAcceptBtn)
    expect(writes).toEqual([])
  })

  it('keeps writes enabled for a legitimate pinned root task with workflow runs', async () => {
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async () => new Response(JSON.stringify(makeWire({
        session_id: 'se_origin',
        task_run_id: 'task_root',
        task: makeTask('task_root', { session_id: 'se_exec', purpose: 'user' }),
        workflow_run_id: 'wf_2',
        workflow_run_ids: ['wf_1', 'wf_2'],
      })), { status: 200, headers: { 'content-type': 'application/json' } }),
    })

    act(() => {
      root.render(
        createElement(TaskArtifactsInspector, {
          target: { taskRunId: 'task_root' },
          active: true,
          client,
          workspaceId: 'ws_3',
          sessionId: 'se_origin',
        }),
      )
    })

    const acceptBtn = await screen.findByRole('button', { name: '接受结果' }) as HTMLButtonElement
    await waitFor(() => expect(acceptBtn.disabled).toBe(false))
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
