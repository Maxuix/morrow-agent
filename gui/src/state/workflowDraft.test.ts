import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api/client'
import type { WorkflowDraftViewWire } from '../api/types'
import { fixtureDraft, THREE_STEP_SOURCE } from '../test/fixtures/workflowEditor'
import { WorkflowDraftController, type WorkflowDraftControllerClient } from './workflowDraft'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

function draftView(overrides: Partial<WorkflowDraftViewWire['draft']> = {}): WorkflowDraftViewWire {
  return fixtureDraft(THREE_STEP_SOURCE, overrides)
}

function clientFor(
  update: WorkflowDraftControllerClient['updateWorkflowDraft'],
  get: WorkflowDraftControllerClient['getWorkflowDraft'] = async () => draftView(),
): WorkflowDraftControllerClient {
  return { updateWorkflowDraft: update, getWorkflowDraft: get }
}

async function settlePromises() {
  await Promise.resolve()
  await Promise.resolve()
}

afterEach(() => vi.useRealTimers())

describe('WorkflowDraftController', () => {
  it('discards unsent edits against the latest verified external draft', async () => {
    const external = draftView({row_version: 3, source: {...THREE_STEP_SOURCE, name: 'External edit'}})
    const update = vi.fn(async () => external)
    const controller = new WorkflowDraftController(clientFor(update))
    controller.load({workspaceId: 'ws_fixture', draftId: 'wdraft_three_step'}, draftView())
    controller.edit({...THREE_STEP_SOURCE, name: 'Local edit'})
    expect(controller.observeServer(external, controller.getState().serverSnapshot!)).toBe('conflict')
    controller.discardLocal()
    expect(controller.getState()).toMatchObject({
      serverSnapshot: external, localSource: external.draft.source, externalDrift: null,
      saveState: 'saved', error: null, acknowledgedGeneration: controller.getState().editGeneration,
    })
    expect(controller.dirty).toBe(false)
    expect(update).not.toHaveBeenCalled()
  })

  it('keeps the original command through discard and preserves drift newer than its acknowledgement', async () => {
    const external = draftView({row_version: 3, source: {...THREE_STEP_SOURCE, name: 'External edit'}})
    const source = {...THREE_STEP_SOURCE, name: 'Submitted edit'}
    const update = vi.fn<WorkflowDraftControllerClient['updateWorkflowDraft']>()
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'connection lost'))
      .mockResolvedValueOnce(draftView({row_version: 2, source}))
    const get = vi.fn().mockResolvedValueOnce(external).mockResolvedValueOnce(draftView())
    const controller = new WorkflowDraftController(clientFor(update, get))
    controller.load({workspaceId: 'ws_fixture', draftId: 'wdraft_three_step'}, draftView())
    controller.edit(source)
    await expect(controller.saveNow()).resolves.toMatchObject({ok: false, reason: 'unknown'})
    await expect(controller.reconcile()).resolves.toBe('conflict')
    const unresolved = controller.getState().unresolvedCommand
    expect(unresolved).not.toBeNull()
    controller.discardLocal()
    expect(controller.getState()).toMatchObject({unresolvedCommand: unresolved, saveState: 'conflict', externalDrift: external})
    expect(controller.dirty).toBe(true)
    await expect(controller.reconcile()).resolves.toBe('conflict')
    expect(update.mock.calls[0]).toEqual(update.mock.calls[1])
    expect(controller.getState()).toMatchObject({unresolvedCommand: null, saveState: 'conflict', externalDrift: external})
    controller.discardLocal()
    expect(controller.getState().serverSnapshot?.draft.row_version).toBe(3)
    expect(controller.dirty).toBe(false)
  })

  it('reactivates after cleanup and confirms a subsequent edit', async () => {
    const update = vi.fn(async (_id, source) => draftView({ source, row_version: 2 }))
    const controller = new WorkflowDraftController(clientFor(update))
    controller.dispose()
    controller.activate()
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    controller.edit({ ...THREE_STEP_SOURCE, name: 'Remounted edit' })
    await expect(controller.saveNow()).resolves.toEqual({ ok: true, reason: 'saved' })
    expect(update).toHaveBeenCalledOnce()
    expect(controller.dirty).toBe(false)
    controller.dispose()
  })

  it('preserves an in-flight save as unknown on cleanup and ignores its late response', async () => {
    const response = deferred<WorkflowDraftViewWire>()
    const source = { ...THREE_STEP_SOURCE, name: 'Pending edit' }
    const update = vi.fn(() => response.promise)
    const controller = new WorkflowDraftController(clientFor(update, async () => draftView({ source, row_version: 2 })), {
      makeCommandId: () => 'cmd_pending',
    })
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    controller.edit(source)
    const saving = controller.saveNow()
    controller.dispose()
    await expect(saving).resolves.toEqual({ ok: false, reason: 'failed' })
    await expect(controller.saveNow()).resolves.toEqual({ ok: false, reason: 'failed' })
    controller.activate()
    expect(controller.getState().pendingCommand).toBeNull()
    expect(controller.getState().unresolvedCommand?.commandId).toBe('cmd_pending')
    await expect(controller.saveNow()).resolves.toEqual({ ok: false, reason: 'unknown' })
    response.resolve(draftView({ source, row_version: 2 }))
    await settlePromises()
    expect(controller.getState().serverSnapshot?.draft.row_version).toBe(1)
    await expect(controller.reconcile()).resolves.toBe('matched')
    expect(controller.dirty).toBe(false)
    expect(update).toHaveBeenCalledTimes(2)
    expect(update.mock.calls[0]).toEqual(update.mock.calls[1])
    controller.dispose()
  })

  it('starts clean before a draft is selected and after loading a server snapshot', () => {
    const controller = new WorkflowDraftController(clientFor(async () => draftView()))
    expect(controller.dirty).toBe(false)
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    expect(controller.dirty).toBe(false)
  })

  it('serializes A/B edits and uses the acknowledged row version for B', async () => {
    vi.useFakeTimers()
    const first = deferred<WorkflowDraftViewWire>()
    const second = deferred<WorkflowDraftViewWire>()
    const calls: Array<{ source: WorkflowDraftViewWire['draft']['source']; row: number; command: string }> = []
    const client = clientFor((_draftId, source, row, command) => {
      calls.push({ source, row, command })
      return calls.length === 1 ? first.promise : second.promise
    })
    const controller = new WorkflowDraftController(client, {
      makeCommandId: value => `cmd_${value}_${calls.length + 1}`,
    })
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())

    const sourceA = { ...THREE_STEP_SOURCE, name: 'A' }
    const sourceB = { ...THREE_STEP_SOURCE, name: 'B' }
    controller.edit(sourceA)
    vi.advanceTimersByTime(400)
    await settlePromises()
    expect(calls).toHaveLength(1)
    expect(calls[0]).toMatchObject({ row: 1, source: sourceA, command: 'cmd_draft_update_1' })

    controller.edit(sourceB)
    first.resolve(draftView({ source: sourceA, source_hash: 'b'.repeat(64), row_version: 2 }))
    await settlePromises()
    expect(controller.getState().localSource?.name).toBe('B')
    vi.advanceTimersByTime(0)
    await settlePromises()
    expect(calls).toHaveLength(2)
    expect(calls[1]).toMatchObject({ row: 2, source: sourceB, command: 'cmd_draft_update_2' })

    second.resolve(draftView({ source: sourceB, source_hash: 'c'.repeat(64), row_version: 3 }))
    await settlePromises()
    expect(controller.getState().saveState).toBe('saved')
    expect(controller.getState().acknowledgedGeneration).toBe(2)
    expect(controller.getState().localSource?.name).toBe('B')
  })

  it('settles the save when a queued edit returns to the newly acknowledged source', async () => {
    vi.useFakeTimers()
    const response = deferred<WorkflowDraftViewWire>()
    const update = vi.fn(() => response.promise)
    const controller = new WorkflowDraftController(clientFor(update))
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    const submitted = { ...THREE_STEP_SOURCE, name: 'Submitted' }
    controller.edit(submitted)
    const saving = controller.saveNow()
    controller.edit({ ...submitted, name: 'Queued' })
    response.resolve(draftView({ source: submitted, row_version: 2 }))
    await settlePromises()
    controller.edit(submitted)
    await expect(saving).resolves.toEqual({ ok: true, reason: 'clean' })
    await vi.runOnlyPendingTimersAsync()
    expect(update).toHaveBeenCalledOnce()
  })

  it('does not let a late response from an old scope overwrite the current draft', async () => {
    const oldResponse = deferred<WorkflowDraftViewWire>()
    const client = clientFor(() => oldResponse.promise)
    const controller = new WorkflowDraftController(client, { debounceMs: 0, makeCommandId: () => 'cmd_old' })
    const oldSource = { ...THREE_STEP_SOURCE, name: 'Old local' }
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_old' }, draftView({ source: THREE_STEP_SOURCE }))
    controller.edit(oldSource)
    await settlePromises()
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_new' }, draftView({ source: { ...THREE_STEP_SOURCE, name: 'New' } }))
    oldResponse.resolve(draftView({ source: oldSource, row_version: 2 }))
    await settlePromises()
    expect(controller.getState().scope).toEqual({ workspaceId: 'ws_fixture', draftId: 'wdraft_new' })
    expect(controller.getState().localSource?.name).toBe('New')
  })

  it('pauses on 409 and does not retry until an explicit reconciliation', async () => {
    vi.useFakeTimers()
    let calls = 0
    const client = clientFor(async () => {
      calls += 1
      throw new ApiError(409, 'conflict', 'Draft row version changed')
    })
    const controller = new WorkflowDraftController(client, { makeCommandId: () => 'cmd_conflict' })
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_conflict' }, draftView())
    controller.edit({ ...THREE_STEP_SOURCE, name: 'Local edit' })
    vi.advanceTimersByTime(400)
    await settlePromises()
    expect(controller.getState().saveState).toBe('conflict')
    expect(controller.getState().unresolvedCommand?.commandId).toBe('cmd_conflict')
    vi.advanceTimersByTime(10_000)
    expect(calls).toBe(1)
    await expect(controller.saveNow()).resolves.toEqual({ ok: false, reason: 'conflict' })
  })

  it('reconciles an unknown result by matching the durable source and keeps invalid saved diagnostics', async () => {
    vi.useFakeTimers()
    const response = deferred<WorkflowDraftViewWire>()
    const invalid = draftView({
      source: { ...THREE_STEP_SOURCE, name: 'Local edit' },
      source_hash: 'd'.repeat(64),
      status: 'invalid',
      row_version: 2,
      diagnostics: [{ severity: 'error', code: 'graph_cycle', message: 'Remove one edge', node_id: 'review', edge_id: null }],
    })
    const update = vi.fn<WorkflowDraftControllerClient['updateWorkflowDraft']>()
      .mockRejectedValueOnce(new ApiError(0, 'network_error', 'connection dropped'))
      .mockResolvedValueOnce(invalid)
    const client = clientFor(update, async () => {
      response.resolve(invalid)
      return response.promise
    })
    const controller = new WorkflowDraftController(client, { debounceMs: 0, makeCommandId: () => 'cmd_unknown' })
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_unknown' }, draftView())
    controller.edit(invalid.draft.source)
    vi.runOnlyPendingTimers()
    await settlePromises()
    expect(controller.getState().saveState).toBe('unknown')
    await expect(controller.reconcile()).resolves.toBe('matched')
    expect(controller.getState().saveState).toBe('saved')
    expect(controller.getState().checkState).toBe('blocked')
    expect(controller.getState().diagnostics[0]?.code).toBe('graph_cycle')
  })

  it('acknowledges the sorted server source after adding a step with one save', async () => {
    vi.useFakeTimers()
    const agent = { ...THREE_STEP_SOURCE.nodes[0]!, node_id: 'agent_4' }
    const local = { ...THREE_STEP_SOURCE, nodes: [...THREE_STEP_SOURCE.nodes, agent] }
    const canonical = { ...local, nodes: [agent, ...THREE_STEP_SOURCE.nodes] }
    const update = vi.fn(async () => draftView({ source: canonical, row_version: 2 }))
    const controller = new WorkflowDraftController(clientFor(update))
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    controller.edit(local)
    await expect(controller.saveNow()).resolves.toEqual({ ok: true, reason: 'saved' })
    await vi.runOnlyPendingTimersAsync()
    expect(update).toHaveBeenCalledOnce()
    expect(controller.dirty).toBe(false)
    expect(controller.getState().localSource?.nodes[0]?.node_id).toBe('agent_4')
  })

  it.each([400, 422])('allows a corrected save after definitive HTTP %i', async status => {
    const update = vi.fn<WorkflowDraftControllerClient['updateWorkflowDraft']>()
      .mockRejectedValueOnce(new ApiError(status, 'invalid', 'Invalid source'))
      .mockImplementationOnce(async (_id, source) => draftView({ source, row_version: 2 }))
    const controller = new WorkflowDraftController(clientFor(update))
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    controller.edit({ ...THREE_STEP_SOURCE, name: 'Bad source' })
    await expect(controller.saveNow()).resolves.toEqual({ ok: false, reason: 'failed' })
    expect(controller.getState().unresolvedCommand).toBeNull()
    controller.edit({ ...THREE_STEP_SOURCE, name: 'Corrected' })
    await expect(controller.saveNow()).resolves.toEqual({ ok: true, reason: 'saved' })
    expect(update.mock.calls[1]?.[2]).toBe(1)
    expect(update.mock.calls[1]?.[3]).not.toBe(update.mock.calls[0]?.[3])
  })

  it.each([1, 2])('reads back after HTTP 500 before retrying the same command from row %i', async row => {
    const source = { ...THREE_STEP_SOURCE, name: 'Saved after 500' }
    const updated = draftView({ source, row_version: 2 })
    const update = vi.fn<WorkflowDraftControllerClient['updateWorkflowDraft']>()
      .mockRejectedValueOnce(new ApiError(500, 'error', 'Connection closed during commit'))
      .mockResolvedValueOnce(updated)
    const get = vi.fn(async () => row === 1 ? draftView() : updated)
    const controller = new WorkflowDraftController(clientFor(update, get))
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    controller.edit(source)
    await expect(controller.saveNow()).resolves.toEqual({ ok: false, reason: 'unknown' })
    await expect(controller.saveNow()).resolves.toEqual({ ok: false, reason: 'unknown' })
    expect(update).toHaveBeenCalledOnce()
    await expect(controller.reconcile()).resolves.toBe('matched')
    expect(get.mock.invocationCallOrder[0]).toBeLessThan(update.mock.invocationCallOrder[1]!)
    expect(update.mock.calls[1]).toEqual(update.mock.calls[0])
    expect(controller.dirty).toBe(false)
  })

  it('blocks an external edit without manufacturing an unresolved command', async () => {
    const update = vi.fn()
    const controller = new WorkflowDraftController(clientFor(update))
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    const baseline = controller.getState().serverSnapshot!
    const remote = draftView({ source: { ...THREE_STEP_SOURCE, name: 'External edit' }, row_version: 2 })
    expect(controller.observeServer(remote, baseline)).toBe('conflict')
    expect(controller.getState().externalDrift).toEqual(remote)
    expect(controller.getState().unresolvedCommand).toBeNull()
    controller.edit({ ...THREE_STEP_SOURCE, name: 'Keep this input' })
    await expect(controller.saveNow()).resolves.toEqual({ ok: false, reason: 'conflict' })
    expect(controller.getState().localSource?.name).toBe('Keep this input')
    expect(update).not.toHaveBeenCalled()
  })

  it.each(['load', 'clear'] as const)('settles a pending save on %s', async change => {
    const response = deferred<WorkflowDraftViewWire>()
    const controller = new WorkflowDraftController(clientFor(() => response.promise))
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_three_step' }, draftView())
    controller.edit({ ...THREE_STEP_SOURCE, name: 'Old local edit' })
    const pending = controller.saveNow()
    if (change === 'load') controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_new' }, draftView())
    else controller.clear()
    await expect(pending).resolves.toEqual({ ok: false, reason: 'failed' })
    response.resolve(draftView({ row_version: 2 }))
    await settlePromises()
    expect(controller.getState().serverSnapshot?.draft.row_version).not.toBe(2)
  })

  it('never writes frozen or rejected drafts and ignores responses after dispose', async () => {
    const update = vi.fn(async () => draftView())
    const controller = new WorkflowDraftController(clientFor(update))
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_frozen' }, draftView({ status: 'frozen', frozen_workflow_revision_id: 'wrev_frozen' }))
    expect(controller.edit({ ...THREE_STEP_SOURCE, name: 'ignored' })).toBe(false)
    controller.flush()
    expect(update).not.toHaveBeenCalled()
    controller.load({ workspaceId: 'ws_fixture', draftId: 'wdraft_rejected' }, draftView({ status: 'rejected' }))
    expect(controller.edit({ ...THREE_STEP_SOURCE, name: 'ignored' })).toBe(false)
    controller.dispose()
    expect(controller.getState().localSource?.name).toBe('三步交付流程')
  })
})
