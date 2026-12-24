// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../../api/client'
import type { TaskArtifactsWire } from '../../api/types'
import { ActivityStore } from '../../state/activity'
import { InspectorStore, type InspectorScope } from '../../state/inspector'
import { inspectorResources } from '../../state/inspectorResources'
import { ChatInspector } from './ChatInspector'

const scope: InspectorScope = { workspaceId: 'ws_term', sessionId: 'se_term' }

const baseFixture: TaskArtifactsWire = {
  schema_version: 1,
  session_id: scope.sessionId,
  task_run_id: 'task_latest',
  title: '命令任务',
  status: 'open',
  purpose: 'user',
  workflow_run_id: null,
  workflow_run_ids: [],
  node_run_id: null,
  task: {
    task_run_id: 'task_latest',
    session_id: scope.sessionId,
    purpose: 'user',
    status: 'open',
    attempt: 1,
    row_version: 1,
    created_at: '2026-01-01T10:00:00+00:00',
    updated_at: '2026-01-01T10:00:00+00:00',
    accepted_at: null,
    closed_at: null,
  },
  outcomes: [],
  artifacts: [],
  files: [],
  command_outputs: [],
  availability: 'empty',
  message: null,
}

const sampleCommand = {
  tool_execution_id: 'tex_1',
  tool_name: 'bash',
  command_class: 'test',
  cwd: 'gui',
  ordinal: 1,
  state: 'succeeded' as const,
  disposition: 'recorded' as const,
  started_at: '2026-01-01T10:00:00+00:00',
  ended_at: '2026-01-01T10:00:01+00:00',
  duration_ms: 1000,
  exit_code: 0,
  signal: null,
  output_artifact_id: null,
  output_availability: 'not_persisted' as const,
  output_excerpt: 'ok',
  output_truncated: false,
  output_source: 'none' as const,
  message: null,
}

describe('TerminalOutputInspector (04.3)', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    sessionStorage.clear()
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

  it('hides filter and auto-scroll when empty, reveals them when commands arrive, and separates empty/filter/offline/expired copy', async () => {
    let mode: 'empty' | 'has_cmd' | 'expired' = 'empty'
    let activityOnline = false
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async url => {
        if (String(url).includes('/snapshot')) {
          if (!activityOnline) {
            return new Response(JSON.stringify({ error: { code: 'not_found', message: 'offline' } }), { status: 404 })
          }
          return Response.json({
            session: { session_id: scope.sessionId },
            activity_epoch: 'ep_1',
            activity_sequence: 1,
            activities: [],
          })
        }
        if (mode === 'expired') {
          return Response.json({
            ...baseFixture,
            availability: 'missing',
            message: '超过 7 天保留期',
          })
        }
        if (mode === 'has_cmd') {
          return Response.json({
            ...baseFixture,
            availability: 'available',
            command_outputs: [sampleCommand],
          })
        }
        return Response.json(baseFixture)
      },
    })
    const store = new InspectorStore()
    store.setScope(scope)
    class FakeSocket {
      onopen?: () => void
      onmessage?: () => void
      onclose?: () => void
      close() {}
    }
    const prevWs = globalThis.WebSocket
    globalThis.WebSocket = FakeSocket as unknown as typeof WebSocket
    const activityStore = new ActivityStore(api, scope.workspaceId, scope.sessionId)
    try {
      await activityStore.start()

      act(() => {
        store.openInspectorTab('terminal')
        root.render(
          <ChatInspector
            store={store}
            bodyProps={{
              client: api,
              workspaceId: scope.workspaceId,
              sessionId: scope.sessionId,
              currentTaskRunId: 'task_latest',
              activityStore,
            }}
          />,
        )
      })

      // 1. Offline + empty vs online + empty
      expect(await screen.findByText(/实时输出已断开/)).toBeTruthy()
      expect(screen.queryByRole('textbox', { name: '过滤命令输出' })).toBeNull()
      expect(screen.queryByRole('button', { name: '自动滚到底部' })).toBeNull()

      activityOnline = true
      await act(async () => {
        await activityStore.start()
      })
      expect(await screen.findByText('本次暂无命令')).toBeTruthy()
      expect(screen.queryByRole('textbox', { name: '过滤命令输出' })).toBeNull()
      expect(screen.queryByRole('button', { name: '自动滚到底部' })).toBeNull()

      // 2. Expired state has distinct message and still no controls
      mode = 'expired'
      await userEvent.setup().click(screen.getByRole('button', { name: '来源详情' }))
      await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
      expect(await screen.findByText(/命令记录已过保留期/)).toBeTruthy()
      expect(screen.queryByRole('textbox', { name: '过滤命令输出' })).toBeNull()

      // 3. Once commands exist, filter & auto-scroll appear; filter mismatch has distinct copy
      mode = 'has_cmd'
      await userEvent.setup().click(screen.getByRole('button', { name: '刷新' }))
      const filterInput = await screen.findByRole('textbox', { name: '过滤命令输出' })
      expect(screen.getByRole('button', { name: '自动滚到底部' })).toBeTruthy()
      await userEvent.setup().type(filterInput, 'missing_query')
      expect(await screen.findByText(/筛选无匹配/)).toBeTruthy()
      await userEvent.setup().click(screen.getByRole('button', { name: '清除筛选' }))
      await waitFor(() => expect(screen.getByRole('button', { name: /第 1 个命令/ })).toBeTruthy())
    } finally {
      activityStore.stop()
      globalThis.WebSocket = prevWs
    }
  })

  it('scroll auto-follow does not change the pinned target task, while 查看最新任务 does', async () => {
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async url => {
        const isPinned = String(url).includes('task_run_id=task_pinned')
        return Response.json({
          ...baseFixture,
          task_run_id: isPinned ? 'task_pinned' : 'task_latest',
          task: { ...baseFixture.task!, task_run_id: isPinned ? 'task_pinned' : 'task_latest' },
          availability: 'available',
          command_outputs: [sampleCommand],
        })
      },
    })
    const store = new InspectorStore()
    store.setScope(scope)

    act(() => {
      store.openInspectorTab('terminal', { taskRunId: 'task_pinned' })
      root.render(
        <ChatInspector
          store={store}
          bodyProps={{
            client: api,
            workspaceId: scope.workspaceId,
            sessionId: scope.sessionId,
            currentTaskRunId: 'task_latest',
          }}
        />,
      )
    })

    const autoFollow = await screen.findByRole('button', { name: '自动滚到底部' })
    expect(autoFollow.getAttribute('aria-pressed')).toBe('true')
    await userEvent.setup().click(autoFollow)
    expect(autoFollow.getAttribute('aria-pressed')).toBe('false')
    expect(screen.getByRole('button', { name: '跳到底部' })).toBeTruthy()
    // Target task remains pinned!
    expect(store.getState().targets.terminal).toEqual({ taskRunId: 'task_pinned' })

    await userEvent.setup().click(screen.getByRole('button', { name: '跳到底部' }))
    expect(autoFollow.getAttribute('aria-pressed')).toBe('true')
    expect(store.getState().targets.terminal).toEqual({ taskRunId: 'task_pinned' })

    // Task switching uses 查看最新任务
    await userEvent.setup().click(screen.getByRole('button', { name: '查看最新任务' }))
    await waitFor(() => expect(store.getState().targets.terminal).toBeUndefined())
  })
})
