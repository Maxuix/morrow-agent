import { describe, expect, it, vi } from 'vitest'
import type { ApiClient, WorkspaceList } from '../api/client'
import {
  PENDING_BUSINESS_OPS_STORAGE_KEY,
  PENDING_WORKSPACE_OPS_STORAGE_KEY,
  PendingOperationsStore,
  businessOperationKey,
  createPendingOperationsStore,
  formatStorageRiskNotice,
  isAutoResumablePhase,
  workspaceOperationKey,
} from './pendingOperations'
import { SafeStorage } from './storage'

function createMemoryBacking(): Storage & { store: Map<string, string> } {
  const store = new Map<string, string>()
  return {
    store,
    get length() {
      return store.size
    },
    clear() {
      store.clear()
    },
    getItem(key: string) {
      return store.get(key) ?? null
    },
    key(index: number) {
      return [...store.keys()][index] ?? null
    },
    removeItem(key: string) {
      store.delete(key)
    },
    setItem(key: string, value: string) {
      store.set(key, String(value))
    },
  }
}

describe('PendingOperationsStore', () => {
  it('persists business operations by composite key in SafeStorage and reloads cleanly', () => {
    const backing = createMemoryBacking()
    const storage1 = new SafeStorage('session', () => backing)
    const store1 = createPendingOperationsStore({
      storage: storage1,
      now: () => '2026-12-15T10:00:00Z',
    })

    const op = store1.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
      opKind: 'fork',
      targetBoundaryKey: 'cp:cp_1',
      commandId: 'cmd_fork_1',
      checkpointId: 'cp_1',
    })

    expect(op.phase).toBe('submitted')
    expect(store1.storageDegraded).toBe(false)
    expect(store1.storageRiskNotice).toBeNull()

    const key = businessOperationKey({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
      opKind: 'fork',
      targetBoundaryKey: 'cp:cp_1',
    })
    expect(store1.getBusinessOp(key)?.commandId).toBe('cmd_fork_1')

    // Simulate same-tab reload with fresh store reading the same SafeStorage backing
    const storage2 = new SafeStorage('session', () => backing)
    const store2 = new PendingOperationsStore({ storage: storage2 })
    const reloaded = store2.findPendingBusinessOps({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
    })
    expect(reloaded).toHaveLength(1)
    expect(reloaded[0]).toMatchObject({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
      opKind: 'fork',
      targetBoundaryKey: 'cp:cp_1',
      commandId: 'cmd_fork_1',
      checkpointId: 'cp_1',
      phase: 'submitted',
    })
  })

  it('never leaks message bodies, user inputs, filesystem paths, attachment bytes, or credentials into serialized storage', () => {
    const backing = createMemoryBacking()
    const storage = new SafeStorage('session', () => backing)
    const store = createPendingOperationsStore({
      storage,
      now: () => '2026-12-15T10:00:00Z',
    })

    const secretMessageBody = 'SUPER_SECRET_USER_PROMPT_TEXT_DO_NOT_PERSIST'
    const secretUserInput = 'DRAFT_INPUT_SHOULD_STAY_IN_RAM'
    const secretPath = '/Users/alice/private-secret-repo/subdir'
    const windowsPath = 'C:\\Users\\alice\\secrets\\notes.txt'
    const secretBytes = 'BASE64_ATTACHMENT_BYTES_QWERTY'
    const secretCredential = 'sk-live-secret-token-99999'

    const op = store.recordBusinessOp(
      {
        coreInstanceId: 'core_1',
        workspaceId: 'ws_a',
        parentSessionId: 'ses_1',
        opKind: 'edit_fork',
        targetBoundaryKey: 'edit:rec_2',
        commandId: 'cmd_edit_1',
        editRecordId: 'rec_2',
        attachments: [
          {
            attachmentId: 'att_1',
            name: '/Users/alice/private-secret-repo/report.pdf',
            cloneCommandId: 'cmd_clone_1',
            completed: false,
          },
          {
            attachmentId: 'att_2',
            name: windowsPath,
            cloneCommandId: 'cmd_clone_2',
            completed: false,
          },
          {
            attachmentId: 'att_3',
            name: '///',
            cloneCommandId: 'cmd_clone_3',
            completed: false,
          },
        ],
        // Inject disallowed extra properties to verify strict allowlist projection
        ...({
          messageBody: secretMessageBody,
          userInput: secretUserInput,
          path: secretPath,
          bytes: secretBytes,
          apiKey: secretCredential,
        } as Record<string, unknown>),
      },
      {
        draftText: secretMessageBody,
        userInput: secretUserInput,
        bytes: secretBytes,
        token: secretCredential,
      },
    )

    store.recordWorkspaceOp(
      {
        coreInstanceId: 'core_1',
        receiptOwnerId: 'ws_default',
        operation: 'register_open',
        commandId: 'cmd_ws_1',
        expectedRevision: 7,
        ...({ path: secretPath, name: 'private-secret-repo', token: secretCredential } as Record<
          string,
          unknown
        >),
      },
      {
        action: 'open',
        path: secretPath,
        token: secretCredential,
      },
    )

    // Basename sanitization for attachments
    expect(op.attachments?.map((a) => a.name)).toEqual(['report.pdf', 'notes.txt', 'attachment'])

    // Volatile RAM payload stays accessible only in memory
    expect(store.getTransientBusinessPayload(op)).toEqual({
      draftText: secretMessageBody,
      userInput: secretUserInput,
      bytes: secretBytes,
      token: secretCredential,
    })
    expect(
      store.getTransientWorkspacePayload({
        coreInstanceId: 'core_1',
        receiptOwnerId: 'ws_default',
        operation: 'register_open',
        commandId: 'cmd_ws_1',
      }),
    ).toEqual({
      action: 'open',
      path: secretPath,
      token: secretCredential,
    })

    // Serialized sessionStorage must contain NONE of the sensitive materials
    const serializedBiz = backing.getItem(PENDING_BUSINESS_OPS_STORAGE_KEY) ?? ''
    const serializedWs = backing.getItem(PENDING_WORKSPACE_OPS_STORAGE_KEY) ?? ''
    const combined = `${serializedBiz}\n${serializedWs}`

    expect(combined).not.toContain(secretMessageBody)
    expect(combined).not.toContain(secretUserInput)
    expect(combined).not.toContain('/Users/alice')
    expect(combined).not.toContain('C:\\Users')
    expect(combined).not.toContain('private-secret-repo')
    expect(combined).not.toContain(secretBytes)
    expect(combined).not.toContain(secretCredential)
    expect(serializedBiz).toContain('report.pdf')
    expect(serializedBiz).toContain('notes.txt')

    // A fresh store after reload does not inherit volatile RAM payloads
    const reloaded = new PendingOperationsStore({
      storage: new SafeStorage('session', () => backing),
    })
    expect(reloaded.getTransientBusinessPayload(op)).toBeUndefined()
  })

  it('degrades gracefully on QuotaExceededError and unavailable storage while exposing storageRiskNotice', () => {
    const quotaBacking = createMemoryBacking()
    quotaBacking.setItem = () => {
      const err = new Error('quota exceeded')
      err.name = 'QuotaExceededError'
      throw err
    }
    const quotaStorage = new SafeStorage('session', () => quotaBacking)
    const quotaStore = createPendingOperationsStore({ storage: quotaStorage })
    const listener = vi.fn()
    quotaStore.subscribe(listener)

    const op = quotaStore.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_1',
      opKind: 'fork',
      targetBoundaryKey: 'end:rec_5',
      commandId: 'cmd_q1',
    })

    expect(quotaStore.storageDegraded).toBe(true)
    expect(quotaStore.storageRiskNotice).toBe(
      formatStorageRiskNotice({
        kind: 'session',
        persistent: false,
        reason: 'quota',
        scopeNotice: null,
      }),
    )
    expect(quotaStore.storageRiskNotice).toContain('存储空间已满')
    expect(quotaStore.getSnapshot().storageDegraded).toBe(true)
    expect(quotaStore.getSnapshot().storageRiskNotice).toBe(quotaStore.storageRiskNotice)
    expect(quotaStore.getSnapshot().businessOps).toEqual([op])
    expect(listener).toHaveBeenCalled()

    // Unavailable storage (SecurityError on access)
    const unavailableStorage = new SafeStorage('session', () => {
      const err = new Error('blocked')
      err.name = 'SecurityError'
      throw err
    })
    const unavailableStore = createPendingOperationsStore({ storage: unavailableStorage })
    expect(unavailableStore.storageDegraded).toBe(true)
    expect(unavailableStore.storageRiskNotice).toContain('存储不可用')
    expect(unavailableStore.getSnapshot().storageRiskNotice).toBe(
      unavailableStore.storageRiskNotice,
    )

    unavailableStore.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_1',
      opKind: 'archive',
      targetBoundaryKey: 'archive:1',
      commandId: 'cmd_u1',
    })
    expect(unavailableStore.getSnapshot().businessOps).toHaveLength(1)
  })

  it('reconciles fork lost-response across same-instance confirmed, unconfirmed retry, instance-changed, and mismatch cases', async () => {
    const backing = createMemoryBacking()
    const store = createPendingOperationsStore({
      storage: new SafeStorage('session', () => backing),
      now: () => '2026-12-15T10:05:00Z',
    })

    const op = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
      opKind: 'fork',
      targetBoundaryKey: 'end:rec_10',
      commandId: 'cmd_fork_same',
      expectedEndRecordId: 'rec_10',
    })

    // 1. Same instance + receipt not found => allows manual retry reusing SAME commandId
    const clientUnconfirmed = {
      commandReceipt: vi.fn().mockResolvedValue({ found: false, receipt: null }),
      workspaces: vi.fn(),
      chatSession: vi.fn(),
    } as unknown as Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>

    const r1 = await store.reconcileBusinessReceipt(clientUnconfirmed, op, 'core_1')
    expect(r1).toEqual({
      status: 'unconfirmed_same_instance',
      canRetrySameCommand: true,
      op,
    })

    // 2. Core instance changed + receipt not found => forbids silent resend!
    const r2 = await store.reconcileBusinessReceipt(clientUnconfirmed, op, 'core_2')
    expect(r2).toEqual({
      status: 'instance_changed_unverified',
      canRetrySameCommand: false,
      receipt: null,
      op,
    })

    // 3. Same instance + receipt found => confirmed with resultSessionId and persisted phase='completed'
    const receipt = {
      command_id: 'cmd_fork_same',
      operation: 'chat_fork',
      result_kind: 'session',
      result_id: 'ses_child_1',
      session_id: 'ses_parent',
      row_version: null,
      created_at: '2026-12-15T10:05:01Z',
    }
    const clientConfirmed = {
      commandReceipt: vi.fn().mockResolvedValue({ found: true, receipt }),
      workspaces: vi.fn(),
      chatSession: vi.fn(),
    } as unknown as Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>

    const r3 = await store.reconcileBusinessReceipt(clientConfirmed, op, 'core_1')
    expect(r3.status).toBe('confirmed')
    if (r3.status === 'confirmed') {
      expect(r3.resultSessionId).toBe('ses_child_1')
      expect(r3.op.phase).toBe('completed')
      expect(r3.op.resultSessionId).toBe('ses_child_1')
    }
    expect(store.getBusinessOp(op)?.resultSessionId).toBe('ses_child_1')

    // 4. Core instance changed + receipt found, verified when workspace and both sessions exist
    const opOther = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
      opKind: 'fork',
      targetBoundaryKey: 'cp:cp_2',
      commandId: 'cmd_fork_cross',
      checkpointId: 'cp_2',
    })
    const crossReceipt = {
      ...receipt,
      command_id: 'cmd_fork_cross',
      result_id: 'ses_child_2',
    }
    const clientCrossVerified = {
      commandReceipt: vi.fn().mockResolvedValue({ found: true, receipt: crossReceipt }),
      workspaces: vi.fn().mockResolvedValue({
        items: [
          {
            workspace_id: 'ws_a',
            path: '/repo/a',
            display_name: 'A',
            available: true,
            last_used_at: null,
            git_root: null,
            removed: false,
          },
        ],
        revision: 1,
      }),
      chatSession: vi.fn().mockResolvedValue({ session: {} }),
    } as unknown as Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>

    const r4 = await store.reconcileBusinessReceipt(clientCrossVerified, opOther, 'core_2')
    expect(r4.status).toBe('confirmed')
    expect(clientCrossVerified.chatSession).toHaveBeenCalledWith('ws_a', 'ses_parent')
    expect(clientCrossVerified.chatSession).toHaveBeenCalledWith('ws_a', 'ses_child_2')

    // 5. Core instance changed + receipt found, but workspace missing => instance_changed_unverified
    const opMissingWs = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_gone',
      parentSessionId: 'ses_parent',
      opKind: 'fork',
      targetBoundaryKey: 'cp:cp_3',
      commandId: 'cmd_fork_gone',
    })
    const clientWsGone = {
      commandReceipt: vi.fn().mockResolvedValue({
        found: true,
        receipt: { ...receipt, command_id: 'cmd_fork_gone', result_id: 'ses_child_3' },
      }),
      workspaces: vi.fn().mockResolvedValue({ items: [], revision: 2 }),
      chatSession: vi.fn(),
    } as unknown as Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>
    const r5 = await store.reconcileBusinessReceipt(clientWsGone, opMissingWs, 'core_2')
    expect(r5).toMatchObject({
      status: 'instance_changed_unverified',
      canRetrySameCommand: false,
    })

    // 6. Receipt mismatch => receipt_mismatch
    const clientMismatch = {
      commandReceipt: vi.fn().mockResolvedValue({
        found: true,
        receipt: { ...receipt, operation: 'session_archive', result_id: 'ses_parent' },
      }),
      workspaces: vi.fn(),
      chatSession: vi.fn(),
    } as unknown as Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>
    const r6 = await store.reconcileBusinessReceipt(clientMismatch, op, 'core_1')
    expect(r6).toMatchObject({ status: 'receipt_mismatch', canRetrySameCommand: false })
  })

  it('tracks edit_fork childSessionId and per-attachment cloneCommandId completion so retries only replay unfinished items', async () => {
    const backing = createMemoryBacking()
    const store = createPendingOperationsStore({
      storage: new SafeStorage('session', () => backing),
      now: () => '2026-12-15T10:10:00Z',
    })

    const op = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
      opKind: 'edit_fork',
      targetBoundaryKey: 'edit:rec_user_1',
      commandId: 'cmd_edit_fork_1',
      editRecordId: 'rec_user_1',
      phase: 'submitted',
      attachments: [
        {
          attachmentId: 'att_1',
          name: '/tmp/a/doc1.txt',
          cloneCommandId: 'cmd_clone_att_1',
          completed: false,
        },
        {
          attachmentId: 'att_2',
          name: '/tmp/b/img2.png',
          cloneCommandId: 'cmd_clone_att_2',
          completed: false,
        },
      ],
    })

    // Fork succeeded -> persist childSessionId immediately as forked_pending_hydrate
    const afterFork = store.updateBusinessOp(op, {
      phase: 'forked_pending_hydrate',
      resultSessionId: 'ses_child_edit',
    })
    expect(afterFork?.resultSessionId).toBe('ses_child_edit')
    expect(store.canAutoSendEditFork(afterFork!)).toBe(false)

    // Attachment 1 succeeds, attachment 2 fails
    const afterAtt1 = store.markAttachmentCloneCompleted(op, 'att_1', 'att_1_cloned')
    expect(afterAtt1).not.toBeNull()
    expect(store.allAttachmentsCloned(afterAtt1!)).toBe(false)
    expect(store.canAutoSendEditFork(afterAtt1!)).toBe(false)

    const pending = store.pendingAttachmentClones(afterAtt1!)
    expect(pending).toEqual([
      {
        attachmentId: 'att_2',
        name: 'img2.png',
        cloneCommandId: 'cmd_clone_att_2',
        completed: false,
      },
    ])

    // Reload from backing storage and verify unfinished attachment keeps original cloneCommandId
    const reloaded = new PendingOperationsStore({
      storage: new SafeStorage('session', () => backing),
    })
    const reloadedOp = reloaded.getBusinessOp(op)!
    expect(reloadedOp.resultSessionId).toBe('ses_child_edit')
    expect(reloadedOp.phase).toBe('forked_pending_hydrate')
    expect(reloaded.pendingAttachmentClones(reloadedOp)).toEqual([
      {
        attachmentId: 'att_2',
        name: 'img2.png',
        cloneCommandId: 'cmd_clone_att_2',
        completed: false,
      },
    ])

    // Complete attachment 2 and hydrate phase => ready to send
    const afterAtt2 = reloaded.markAttachmentCloneCompleted(op, 'att_2', 'att_2_cloned')!
    expect(reloaded.pendingAttachmentClones(afterAtt2)).toEqual([])
    expect(reloaded.allAttachmentsCloned(afterAtt2)).toBe(true)
    expect(reloaded.canAutoSendEditFork(afterAtt2)).toBe(false)

    const ready = reloaded.updateBusinessOp(op, { phase: 'completed' })!
    expect(reloaded.canAutoSendEditFork(ready)).toBe(true)

    // Reconciling edit_fork receipt before hydrate stays forked_pending_hydrate (not completed)
    const editSubmitted = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_parent',
      opKind: 'edit_fork',
      targetBoundaryKey: 'edit:rec_user_2',
      commandId: 'cmd_edit_fork_2',
      editRecordId: 'rec_user_2',
    })
    const reconcileClient = {
      commandReceipt: vi.fn().mockResolvedValue({
        found: true,
        receipt: {
          command_id: 'cmd_edit_fork_2',
          operation: 'chat_fork',
          result_kind: 'session',
          result_id: 'ses_child_edit_2',
          session_id: 'ses_parent',
          row_version: null,
          created_at: '2026-12-15T10:12:00Z',
        },
      }),
      workspaces: vi.fn(),
      chatSession: vi.fn(),
    } as unknown as Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>
    const editRes = await store.reconcileBusinessReceipt(reconcileClient, editSubmitted, 'core_1')
    expect(editRes.status).toBe('confirmed')
    if (editRes.status === 'confirmed') {
      expect(editRes.op.phase).toBe('forked_pending_hydrate')
      expect(editRes.resultSessionId).toBe('ses_child_edit_2')
    }
  })

  it('reconciles separate cancel vs archive receipts and workspace management ops indexed by (coreInstanceId, receiptOwnerId, operation, commandId)', async () => {
    const backing = createMemoryBacking()
    const store = createPendingOperationsStore({
      storage: new SafeStorage('session', () => backing),
      now: () => '2026-12-15T10:15:00Z',
    })

    // Archive with separate cancelCommandId and archiveCommandId
    const archiveOp = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_b',
      parentSessionId: 'ses_b1',
      opKind: 'archive',
      targetBoundaryKey: 'archive:1',
      commandId: 'cmd_cancel_1',
      cancelCommandId: 'cmd_cancel_1',
      cancelTaskId: 'task_9',
      cancelTaskRowVersion: 4,
      archiveCommandId: 'cmd_archive_1',
      phase: 'submitted',
    })

    const client = {
      commandReceipt: vi
        .fn()
        .mockResolvedValueOnce({
          found: true,
          receipt: {
            command_id: 'cmd_cancel_1',
            operation: 'task_cancel',
            result_kind: 'task',
            result_id: 'task_9',
            session_id: 'ses_b1',
            row_version: 5,
            created_at: '2026-12-15T10:15:01Z',
          },
        })
        .mockResolvedValueOnce({
          found: true,
          receipt: {
            command_id: 'cmd_archive_1',
            operation: 'session_archive',
            result_kind: 'session',
            result_id: 'ses_b1',
            session_id: 'ses_b1',
            row_version: null,
            created_at: '2026-12-15T10:15:02Z',
          },
        }),
      workspaces: vi.fn(),
      chatSession: vi.fn(),
    } as unknown as Pick<ApiClient, 'commandReceipt' | 'workspaces' | 'chatSession'>

    // Auto-detects target='cancel' when cancelCommandId exists without archivePrecondition
    const cancelReconcile = await store.reconcileBusinessReceipt(client, archiveOp, 'core_1')
    expect(client.commandReceipt).toHaveBeenNthCalledWith(1, 'ws_b', 'cmd_cancel_1')
    expect(cancelReconcile.status).toBe('confirmed')
    if (cancelReconcile.status === 'confirmed') {
      // Cancelling the task does NOT mark archive completed
      expect(cancelReconcile.op.phase).toBe('submitted')
    }

    // Move to task_cancelled_archive_pending -> auto-detects target='archive'
    const pendingArchiveOp = store.updateBusinessOp(archiveOp, {
      phase: 'task_cancelled_archive_pending',
      archivePrecondition: {
        session_id: 'ses_b1',
        updated_at: '2026-12-15T10:15:01Z',
        end_record_id: 'rec_12',
      },
    })!

    const archiveReconcile = await store.reconcileBusinessReceipt(client, pendingArchiveOp, 'core_1')
    expect(client.commandReceipt).toHaveBeenNthCalledWith(2, 'ws_b', 'cmd_archive_1')
    expect(archiveReconcile.status).toBe('confirmed')
    if (archiveReconcile.status === 'confirmed') {
      expect(archiveReconcile.op.phase).toBe('completed')
      expect(archiveReconcile.resultSessionId).toBe('ses_b1')
    }

    // Workspace management ops indexed by (coreInstanceId, receiptOwnerId, operation, commandId)
    const wsKey = workspaceOperationKey({
      coreInstanceId: 'core_1',
      receiptOwnerId: 'ws_default_a',
      operation: 'register_create',
      commandId: 'cmd_reg_b',
    })
    const wsOp = store.recordWorkspaceOp(
      {
        coreInstanceId: 'core_1',
        receiptOwnerId: 'ws_default_a',
        operation: 'register_create',
        commandId: 'cmd_reg_b',
        expectedRevision: 3,
      },
      { action: 'create', path: '/tmp/projects/b', name: 'b' },
    )
    expect(workspaceOperationKey(wsOp)).toBe(wsKey)
    expect(wsOp.workspaceId).toBeUndefined()
    expect(store.listWorkspaceManagementOps('core_1')).toHaveLength(1)

    const wsListPayload: WorkspaceList = {
      items: [
        {
          workspace_id: 'ws_b',
          path: '/tmp/projects/b',
          display_name: 'b',
          available: true,
          last_used_at: null,
          git_root: null,
        },
      ],
      revision: 4,
      receipt_owner_id: 'ws_default_a',
    }
    const wsClient = {
      workspaceCommandReceipt: vi.fn().mockResolvedValue({
        found: true,
        matched: true,
        receipt: {
          command_id: 'cmd_reg_b',
          operation: 'workspace_register',
          result_kind: 'workspace',
          result_id: 'ws_b',
          created_at: '2026-12-15T10:16:00Z',
        },
      }),
      workspaces: vi.fn().mockResolvedValue(wsListPayload),
    } as unknown as Pick<ApiClient, 'workspaceCommandReceipt' | 'workspaces'>

    const wsConfirmed = await store.reconcileWorkspaceOp(wsClient, wsOp, 'core_1')
    expect(wsClient.workspaceCommandReceipt).toHaveBeenCalledWith({
      receipt_owner_id: 'ws_default_a',
      command_id: 'cmd_reg_b',
      operation: 'workspace_register',
      payload: { action: 'create', path: '/tmp/projects/b', name: 'b' },
    })
    expect(wsConfirmed).toMatchObject({
      status: 'confirmed',
      workspace: expect.objectContaining({ workspace_id: 'ws_b' }),
    })

    // Without RAM payload (e.g. after tab reload) on same instance -> needs_path_reselection
    const reloaded = new PendingOperationsStore({
      storage: new SafeStorage('session', () => backing),
    })
    const reloadedWsOp = reloaded.listWorkspaceManagementOps('core_1')[0]!
    const wsNeedsPath = await reloaded.reconcileWorkspaceOp(wsClient, reloadedWsOp, 'core_1')
    expect(wsNeedsPath).toMatchObject({
      status: 'needs_path_reselection',
      hasExactParams: false,
    })

    // Across Core restart -> instance_changed_reconcile_list
    const wsChangedInstance = await reloaded.reconcileWorkspaceOp(wsClient, reloadedWsOp, 'core_2')
    expect(wsChangedInstance).toMatchObject({
      status: 'instance_changed_reconcile_list',
      hasExactParams: false,
    })
  })

  it('stops auto-resumption when target boundary, session, or workspace changes', () => {
    const backing = createMemoryBacking()
    const store = createPendingOperationsStore({
      storage: new SafeStorage('session', () => backing),
      now: () => '2026-12-15T10:20:00Z',
    })

    const oldForkSubmitted = store.recordBusinessOp(
      {
        coreInstanceId: 'core_1',
        workspaceId: 'ws_a',
        parentSessionId: 'ses_1',
        opKind: 'fork',
        targetBoundaryKey: 'cp:cp_1',
        commandId: 'cmd_old_fork',
      },
      { note: 'volatile' },
    )
    const oldArchivePending = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_a',
      parentSessionId: 'ses_1',
      opKind: 'archive',
      targetBoundaryKey: 'archive:t1',
      commandId: 'cmd_cancel_old',
      archiveCommandId: 'cmd_arch_old',
      phase: 'task_cancelled_archive_pending',
      archivePrecondition: {
        session_id: 'ses_1',
        updated_at: '2026-12-15T10:19:00Z',
        end_record_id: 'rec_8',
      },
    })
    const currentFork = store.recordBusinessOp({
      coreInstanceId: 'core_1',
      workspaceId: 'ws_b',
      parentSessionId: 'ses_2',
      opKind: 'fork',
      targetBoundaryKey: 'cp:cp_2',
      commandId: 'cmd_new_fork',
    })

    expect(isAutoResumablePhase('submitted')).toBe(true)
    expect(isAutoResumablePhase('task_cancelled_archive_pending')).toBe(true)
    expect(isAutoResumablePhase('forked_pending_hydrate')).toBe(true)
    expect(isAutoResumablePhase('needs_confirm')).toBe(false)
    expect(isAutoResumablePhase('completed')).toBe(false)

    // User switched to ws_b / ses_2 / cp:cp_2 => supersede all other targets in core_1
    const affected = store.supersedeOtherTargets({
      coreInstanceId: 'core_1',
      keepWorkspaceId: 'ws_b',
      keepParentSessionId: 'ses_2',
      keepTargetBoundaryKey: 'cp:cp_2',
    })

    expect(affected).toHaveLength(2)
    // Submitted op is removed and its volatile payload cleared
    expect(store.getBusinessOp(oldForkSubmitted)).toBeUndefined()
    expect(store.getTransientBusinessPayload(oldForkSubmitted)).toBeUndefined()

    // Partially completed op moves to needs_confirm (evidence preserved, auto-resume stopped)
    const demoted = store.getBusinessOp(oldArchivePending)!
    expect(demoted.phase).toBe('needs_confirm')
    expect(demoted.archivePrecondition?.updated_at).toBe('2026-12-15T10:19:00Z')
    expect(isAutoResumablePhase(demoted.phase)).toBe(false)

    // Kept target remains untouched
    expect(store.getBusinessOp(currentFork)?.phase).toBe('submitted')
  })
})
