import { describe, expect, it, vi } from 'vitest'
import { ApiClient, ApiError, formatApiError } from './client'

interface RecordedRequest {
  url: string
  authorization: string | null
}

function scriptedFetch(
  reply: { status?: number; body?: unknown; headers?: Record<string, string> },
  recorded: RecordedRequest[] = [],
): { fetchImpl: typeof fetch; recorded: RecordedRequest[] } {
  const fetchImpl: typeof fetch = async (input, init) => {
    const headers = new Headers(init?.headers)
    recorded.push({ url: String(input), authorization: headers.get('authorization') })
    return new Response(JSON.stringify(reply.body ?? null), {
      status: reply.status ?? 200,
      headers: reply.headers,
    })
  }
  return { fetchImpl, recorded }
}

describe('ApiClient', () => {
  it('sends the bearer token on every call and builds relative URLs', async () => {
    const { fetchImpl, recorded } = scriptedFetch({
      body: { protocol_version: 1, workspace_id: 'ws_1', latest_cursor: 7 },
    })
    const client = new ApiClient({ baseUrl: '', token: 'secret-token', fetchImpl })

    const meta = await client.meta()

    expect(meta.workspace_id).toBe('ws_1')
    expect(recorded).toEqual([{ url: '/v1/meta', authorization: 'Bearer secret-token' }])
  })

  it('types the frozen task_workflow capability advertised by Core', async () => {
    const { fetchImpl, recorded } = scriptedFetch({
      body: {
        protocol_version: 1,
        interaction_protocol_version: 1,
        workspace_id: 'ws_1',
        execution_ready: true,
        features: { chat: { available: true } },
        limits: { text_chars: 4096 },
        task_workflow: {
          schema: 1,
          planning: true,
          start: true,
          control: true,
          pause: true,
          change: true,
          apply_change: true,
          resume: true,
          repair: true,
        },
      },
    })
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })
    const caps = await client.capabilities()
    expect(caps.task_workflow).toEqual({
      schema: 1,
      planning: true,
      start: true,
      control: true,
      pause: true,
      change: true,
      apply_change: true,
      resume: true,
      repair: true,
    })
    expect(recorded).toEqual([{ url: '/v1/capabilities', authorization: 'Bearer t' }])
  })

  it('treats missing or disabled task_workflow planning as the rollback entry', async () => {
    const { taskWorkflowAvailable } = await import('./chat')
    expect(taskWorkflowAvailable(undefined)).toBe(false)
    expect(taskWorkflowAvailable({
      interaction_protocol_version: 1, workspace_id: 'ws', execution_ready: true, features: {}, limits: {},
    })).toBe(false)
    expect(taskWorkflowAvailable({
      interaction_protocol_version: 1, workspace_id: 'ws', execution_ready: true, features: {}, limits: {},
      task_workflow: { schema: 1, planning: false, start: true, control: true, pause: true, change: true, apply_change: true, resume: true, repair: true },
    })).toBe(false)
  })

  it('builds the events paging query with after/limit', async () => {
    const { fetchImpl, recorded } = scriptedFetch({
      body: { events: [], latest_cursor: 0, has_more: false },
    })
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })

    await client.events(41)
    await client.events(9, 25)

    expect(recorded.map((r) => r.url)).toEqual([
      '/v1/events?after=41&limit=100',
      '/v1/events?after=9&limit=25',
    ])
  })

  it('surfaces error bodies as ApiError with status and code', async () => {
    const { fetchImpl } = scriptedFetch({
      status: 401,
      body: { error: { code: 'unauthorized', message: 'invalid session token' } },
    })
    const client = new ApiClient({ baseUrl: '', token: 'bad', fetchImpl })

    const failure = await client.snapshot().catch((error: unknown) => error)

    expect(failure).toBeInstanceOf(ApiError)
    const apiError = failure as ApiError
    expect(apiError.status).toBe(401)
    expect(apiError.code).toBe('unauthorized')
    expect(apiError.message).toBe('invalid session token')
  })

  it('preserves structured Workflow compile diagnostics on API errors', async () => {
    const diagnostic = {
      severity: 'error',
      code: 'edge_endpoint_invalid',
      message: 'edge endpoint is missing',
      node_id: null,
      edge_id: 'alpha->gamma',
    }
    const { fetchImpl } = scriptedFetch({
      status: 400,
      body: {
        error: {
          code: 'workflow_compilation_failed',
          message: 'Workflow compilation failed',
          diagnostics: [diagnostic, { severity: 'secret', code: 3 }],
        },
      },
    })
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })

    const failure = (await client.listWorkflowDrafts().catch(
      (error: unknown) => error,
    )) as ApiError

    expect(failure.diagnostics).toEqual([diagnostic])
  })

  it('carries Retry-After on 503 busy responses', async () => {
    const { fetchImpl } = scriptedFetch({
      status: 503,
      body: { error: { code: 'busy', message: 'command queue is full' } },
      headers: { 'retry-after': '1' },
    })
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })

    const failure = (await client.listApprovals().catch((error: unknown) => error)) as ApiError

    expect(failure).toBeInstanceOf(ApiError)
    expect(failure.status).toBe(503)
    expect(failure.code).toBe('busy')
    expect(failure.retryAfterSeconds).toBe(1)
  })

  it('falls back to a generic ApiError for non-JSON error bodies', async () => {
    const fetchImpl: typeof fetch = async () =>
      new Response('gateway exploded', { status: 502, headers: { 'content-type': 'text/plain' } })
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })

    const failure = (await client.meta().catch((error: unknown) => error)) as ApiError

    expect(failure).toBeInstanceOf(ApiError)
    expect(failure.status).toBe(502)
    expect(failure.code).toBe('unknown')
  })

  it('unwraps detail envelopes for sessions, tasks, runs and nodes', async () => {
    const bodies: Record<string, unknown> = {
      '/v1/sessions/ses_1': { session: { session_id: 'ses_1' } },
      '/v1/tasks/task_1': { task: { task_run_id: 'task_1' } },
      '/v1/workflow-runs/wrun_1': { view: { run: { workflow_run_id: 'wrun_1' } } },
      '/v1/workflow-runs/wrun_1/nodes/nrun_1': { view: { node: { node_run_id: 'nrun_1' } } },
    }
    const fetchImpl: typeof fetch = async (input) => {
      const body = bodies[String(input)]
      return new Response(JSON.stringify(body), { status: body === undefined ? 404 : 200 })
    }
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })

    await expect(client.getSession('ses_1')).resolves.toEqual({ session_id: 'ses_1' })
    await expect(client.getTask('task_1')).resolves.toEqual({ task_run_id: 'task_1' })
    await expect(client.getRunView('wrun_1')).resolves.toEqual({
      run: { workflow_run_id: 'wrun_1' },
    })
    await expect(client.getNodeView('wrun_1', 'nrun_1')).resolves.toEqual({
      node: { node_run_id: 'nrun_1' },
    })
  })

  it('sends authenticated JSON mutations through POST and PUT', async () => {
    const requests: Array<{ method: string; contentType: string | null; body: unknown }> = []
    const fetchImpl: typeof fetch = async (_input, init) => {
      const headers = new Headers(init?.headers)
      requests.push({
        method: init?.method ?? 'GET',
        contentType: headers.get('content-type'),
        body: JSON.parse(String(init?.body)),
      })
      return new Response(
        JSON.stringify({ result: { workflow_draft: { draft: { row_version: 2 } } } }),
      )
    }
    const client = new ApiClient({ baseUrl: '', token: 'editor-token', fetchImpl })
    const source = { workflow_definition_id: 'flow' } as never

    await client.createWorkflowDraft(source, 1, 'cmd_create', 'draft_1')
    await client.updateWorkflowDraft('draft_1', source, 1, 'cmd_update')

    expect(requests).toEqual([
      {
        method: 'POST',
        contentType: 'application/json',
        body: {
          command_id: 'cmd_create',
          draft_id: 'draft_1',
          source,
          expected_source_revision: 1,
        },
      },
      {
        method: 'PUT',
        contentType: 'application/json',
        body: {
          command_id: 'cmd_update',
          source,
          expected_row_version: 1,
        },
      },
    ])
  })

  it('keeps workspace file requests scoped to the client workspace', async () => {
    const { fetchImpl, recorded } = scriptedFetch({ body: {} })
    const client = new ApiClient({ baseUrl: '', token: 't', workspaceId: 'ws_1', fetchImpl })

    await client.workspaceFileTree('.')

    expect(recorded.map(item => item.url)).toEqual([
      '/v1/workspaces/ws_1/files/tree?path=.',
    ])
  })
})

it('scopes legacy resources while preserving global discovery and explicit chat scope', async () => {
  const {fetchImpl,recorded}=scriptedFetch({body:{}})
  const client=new ApiClient({baseUrl:'',token:'t',workspaceId:'ws_b',fetchImpl})
  await client.meta()
  await client.events(0)
  await client.workspaces()
  await client.chatSession('ws_a','ses_a')
  await client.sessionMetadata('ws_b','ses_b',{command_id:'cmd_name',expected_revision:2,title:'项目'})
  expect(recorded.map(r=>r.url)).toEqual(['/v1/workspaces/ws_b/meta','/v1/workspaces/ws_b/events?after=0&limit=100','/v1/workspaces','/v1/workspaces/ws_a/sessions/ses_a','/v1/workspaces/ws_b/sessions/ses_b/metadata'])
  expect(client.scopePath('/v1/events/stream')).toBe('/v1/workspaces/ws_b/events/stream')
})

describe('structured ApiClient error handling', () => {
  it('wraps corrupt JSON responses as structured invalid_response without leaking raw parser messages', async () => {
    const fetchImpl: typeof fetch = async () =>
      new Response('<html>502 Bad Gateway', {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })

    await expect(client.providerSettings()).rejects.toMatchObject({
      status: 200,
      code: 'invalid_response',
    })
    try {
      await client.providerSettings()
    } catch (error) {
      expect(error).toBeInstanceOf(ApiError)
      expect(formatApiError(error, 'fallback')).toBe('服务响应损坏或格式无效，请重试。')
    }
  })

  it('wraps offline TypeError failures and structured model_not_found errors cleanly', async () => {
    const offlineClient = new ApiClient({
      baseUrl: '',
      token: 't',
      fetchImpl: async () => {
        throw new TypeError('Failed to fetch')
      },
    })
    await expect(offlineClient.providerSettings()).rejects.toMatchObject({
      status: 0,
      code: 'network_error',
    })
    try {
      await offlineClient.providerSettings()
    } catch (error) {
      expect(formatApiError(error, 'fallback')).toBe('无法连接到服务，请检查本地服务是否正在运行。')
    }

    const notFoundClient = new ApiClient({
      baseUrl: '',
      token: 't',
      fetchImpl: async () =>
        new Response(
          JSON.stringify({
            error: {
              code: 'model_not_found',
              message: 'No such model',
              model_id: 'offline',
              http_status: 404,
            },
          }),
          { status: 404, headers: { 'content-type': 'application/json' } },
        ),
    })
    try {
      await notFoundClient.providerSettings()
    } catch (error) {
      expect(error).toBeInstanceOf(ApiError)
      expect((error as ApiError).detail).toEqual({ modelId: 'offline', httpStatus: 404 })
      expect(formatApiError(error, 'fallback')).toBe('找不到模型 offline')
    }
  })
})

describe('S2-B4-2 session actions, command receipt, and workspace-scoped tasks', () => {
  it('calls workspace-scoped sessionActions, commandReceipt, getTaskInWorkspace, and cancelTaskInWorkspace even when client has another ambient workspaceId', async () => {
    const requests: Array<{ url: string; method: string; body: unknown }> = []
    const fetchImpl: typeof fetch = async (input, init) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : null
      requests.push({ url, method, body })

      if (url === '/v1/workspaces/ws_other/sessions/ses_1/actions') {
        return new Response(
          JSON.stringify({
            session: {
              session_id: 'ses_1',
              lifecycle: 'active',
              health: 'ok',
              created_at: '2026-12-15T00:00:00Z',
              updated_at: '2026-12-15T00:01:00Z',
              current_task_run_id: 'task_1',
              parent_session_id: null,
            },
            metadata: { title: 'Demo', pinned: false, revision: 1 },
            current_task: {
              task_run_id: 'task_1',
              session_id: 'ses_1',
              purpose: 'user',
              status: 'open',
              attempt: 1,
              row_version: 3,
              created_at: '2026-12-15T00:00:00Z',
              updated_at: '2026-12-15T00:01:00Z',
              accepted_at: null,
              closed_at: null,
              cancellable: true,
            },
            driving: false,
            queued_input_count: 0,
            is_user_session: true,
            active_workflow_runs: [],
            actions: {
              archive: { allowed: true, mode: 'cancel_task_first', reasons: ['cancellable_task'] },
              unarchive: { allowed: false, mode: 'blocked', reasons: ['not_archived'] },
              fork: { allowed: true, mode: 'allowed', reasons: [] },
            },
          }),
        )
      }
      if (url === '/v1/workspaces/ws_other/commands/cmd_abc') {
        return new Response(
          JSON.stringify({
            found: true,
            receipt: {
              command_id: 'cmd_abc',
              operation: 'chat_fork',
              result_kind: 'session',
              result_id: 'ses_child',
              session_id: 'ses_1',
              row_version: null,
              created_at: '2026-12-15T00:02:00Z',
            },
          }),
        )
      }
      if (url === '/v1/workspaces/ws_other/tasks/task_1') {
        return new Response(
          JSON.stringify({
            task: {
              task_run_id: 'task_1',
              session_id: 'ses_1',
              purpose: 'user',
              status: 'open',
              attempt: 1,
              row_version: 3,
              created_at: '2026-12-15T00:00:00Z',
              updated_at: '2026-12-15T00:01:00Z',
              accepted_at: null,
              closed_at: null,
            },
          }),
        )
      }
      if (url === '/v1/workspaces/ws_other/tasks/task_1/cancel') {
        return new Response(
          JSON.stringify({
            result: {
              task: {
                task_run_id: 'task_1',
                session_id: 'ses_1',
                purpose: 'user',
                status: 'cancelled',
                attempt: 1,
                row_version: 4,
                created_at: '2026-12-15T00:00:00Z',
                updated_at: '2026-12-15T00:03:00Z',
                accepted_at: null,
                closed_at: '2026-12-15T00:03:00Z',
              },
              archive_precondition: {
                session_id: 'ses_1',
                updated_at: '2026-12-15T00:03:00Z',
                end_record_id: 'rec_9',
              },
            },
            receipt: { disposition: 'accepted' },
          }),
        )
      }
      if (url === '/v1/workspaces/ws_other/sessions/ses_1/archive') {
        return new Response(
          JSON.stringify({
            session: {
              session_id: 'ses_1',
              lifecycle: 'archived',
              health: 'ok',
              created_at: '2026-12-15T00:00:00Z',
              updated_at: '2026-12-15T00:04:00Z',
              current_task_run_id: null,
              parent_session_id: null,
            },
            receipt: { disposition: 'replay' },
          }),
        )
      }
      return new Response('not found', { status: 404 })
    }

    const client = new ApiClient({ baseUrl: '', token: 't', workspaceId: 'ws_active', fetchImpl })

    const actions = await client.sessionActions('ws_other', 'ses_1')
    expect(actions.actions.archive.mode).toBe('cancel_task_first')
    expect(actions.current_task?.cancellable).toBe(true)

    const receipt = await client.commandReceipt('ws_other', 'cmd_abc')
    expect(receipt.found).toBe(true)
    expect(receipt.receipt?.result_id).toBe('ses_child')

    const task = await client.getTaskInWorkspace('ws_other', 'task_1')
    expect(task.task_run_id).toBe('task_1')

    const cancelWithGuard = await client.cancelTaskInWorkspace('ws_other', 'task_1', 3, 'cmd_cancel_1', {
      session_id: 'ses_1',
      expected_updated_at: '2026-12-15T00:01:00Z',
      expected_end_record_id: 'rec_9',
    })
    expect(cancelWithGuard).toEqual({
      task: expect.objectContaining({ status: 'cancelled', row_version: 4 }),
      archive_precondition: {
        session_id: 'ses_1',
        updated_at: '2026-12-15T00:03:00Z',
        end_record_id: 'rec_9',
      },
      disposition: 'accepted',
    })

    await client.cancelTaskInWorkspace('ws_other', 'task_1', 3, 'cmd_cancel_legacy')

    const archived = await client.sessionLifecycle(
      'ws_other',
      'ses_1',
      'archive',
      '2026-12-15T00:03:00Z',
      'cmd_archive_1',
    )
    expect(archived.session.lifecycle).toBe('archived')
    expect(archived.disposition).toBe('replay')

    expect(requests.map((r) => `${r.method} ${r.url}`)).toEqual([
      'GET /v1/workspaces/ws_other/sessions/ses_1/actions',
      'GET /v1/workspaces/ws_other/commands/cmd_abc',
      'GET /v1/workspaces/ws_other/tasks/task_1',
      'POST /v1/workspaces/ws_other/tasks/task_1/cancel',
      'POST /v1/workspaces/ws_other/tasks/task_1/cancel',
      'POST /v1/workspaces/ws_other/sessions/ses_1/archive',
    ])
    expect(requests[3]?.body).toEqual({
      command_id: 'cmd_cancel_1',
      expected_row_version: 3,
      archive_guard: {
        session_id: 'ses_1',
        expected_updated_at: '2026-12-15T00:01:00Z',
        expected_end_record_id: 'rec_9',
      },
    })
    expect(requests[4]?.body).toEqual({
      command_id: 'cmd_cancel_legacy',
      expected_row_version: 3,
    })
  })
})

it('binds the node correction to the same session in the route and request body', async () => {
  const client = new ApiClient({
    baseUrl: '', token: '',
    fetchImpl: async (url, init) => {
      expect(String(url)).toContain('/sessions/ses_root/task-plan/node-steer')
      expect(JSON.parse(String(init?.body))).toEqual({
        session_id: 'ses_root', command_id: 'cmd_steer', workflow_run_id: 'wrun_1',
        node_run_id: 'nrun_1', text: 'include units',
      })
      return Response.json({ disposition: 'accepted' })
    },
  })
  const result = await client.chatNodeSteer('ws_test', 'ses_root', {
    command_id: 'cmd_steer', workflow_run_id: 'wrun_1', node_run_id: 'nrun_1', text: 'include units',
  })
  expect(result.disposition).toBe('accepted')
})


it.each([false, true])('only withdraws blocked steering after confirmation (%s)', async accept => {
  const calls: Record<string, unknown>[] = []
  const fetchImpl: typeof fetch = async (_, init) => {
    calls.push(JSON.parse(String(init?.body)))
    return calls.length === 1
      ? Response.json({error: {code:'conflict', message:'blocked', details:{blocked_steering_count:17}}}, {status:409})
      : Response.json({result:{driving:true}})
  }
  const client = new ApiClient({baseUrl:'',token:'',fetchImpl})
  vi.stubGlobal('window', {confirm: () => accept})
  try {
    const result = client.resumeRun('wrun_demo','cmd_continue',8)
    if (accept) await expect(result).resolves.toMatchObject({driving:true})
    else await expect(result).rejects.toMatchObject({status:409})
    expect(calls).toHaveLength(accept ? 2 : 1)
    expect(calls[0]).not.toHaveProperty('discard_blocked_steering')
    if (accept) expect(calls[1]).toEqual({...calls[0],discard_blocked_steering:true})
  } finally {
    vi.unstubAllGlobals()
  }
})

it('resolveApproval sends only command_id and decision without legacy approved flag', async () => {
  const bodies: Array<{ url: string; body: Record<string, unknown> }> = []
  const fetchImpl: typeof fetch = async (input, init) => {
    bodies.push({ url: String(input), body: JSON.parse(String(init?.body)) })
    return Response.json({ result: { approval: { approval_id: 'apr_1' }, delivery: 'live', executed: false } })
  }
  const client = new ApiClient({ baseUrl: '', token: 't', fetchImpl })
  await client.resolveApproval('apr_1', 'allow_once', 'cmd_apr_1')
  await client.resolveApproval('apr_1', 'deny', 'cmd_apr_2')
  expect(bodies).toEqual([
    { url: '/v1/approvals/apr_1/resolve', body: { command_id: 'cmd_apr_1', decision: 'allow_once' } },
    { url: '/v1/approvals/apr_1/resolve', body: { command_id: 'cmd_apr_2', decision: 'deny' } },
  ])
})
