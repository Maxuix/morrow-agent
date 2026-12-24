// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiClient } from '../../api/client'
import type { ChangePage } from '../../api/changes'
import { NavigationStore } from '../../state/navigation'
import { inspectorResources } from '../../state/inspectorResources'
import { SidebarStore } from '../../state/sidebar'
import { SyncStore } from '../../state/sync'
import { AppShell } from '../AppShell'

vi.mock('../Sidebar', () => ({
  WorkspaceSidebar: ({ onNavigate }: { onNavigate: (loc: unknown) => void }) => (
    <nav aria-label="侧栏">
      <button type="button" onClick={() => onNavigate({ kind: 'settings', section: 'providers' })}>
        打开设置
      </button>
    </nav>
  ),
}))

vi.mock('../settings/LazySettingsPage', () => ({
  LazySettingsPage: ({ onBack }: { onBack?: () => void }) => (
    <main aria-label="设置">
      <button type="button" onClick={() => onBack?.()}>返回对话</button>
    </main>
  ),
}))

describe('M08-03 AppShell foreground gating & background sync continuity', () => {
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    sessionStorage.clear()
    inspectorResources.clear()
    window.history.replaceState(null, '', '#/chat')
  })

  it('keeps changes panel open across settings shortcut, continues sync cursor, and restores focus on return', async () => {
    vi.stubGlobal('matchMedia', () => ({
      matches: false,
      addEventListener: () => {},
      removeEventListener: () => {},
    }))
    let chatSocket: { onmessage?: (e: { data: string }) => void } | undefined
    class Socket {
      onopen?: () => void
      onmessage?: (e: { data: string }) => void
      constructor() { queueMicrotask(() => this.onopen?.()) }
      send() {
        chatSocket = this
        this.onmessage?.({ data: JSON.stringify({ workspace_id: 'ws_m08', session_id: 'ses_m08', type: 'hello', stream_epoch: 'ep_1', sequence: 1 }) })
      }
      close() {}
    }
    vi.stubGlobal('WebSocket', Socket)

    let changeReads = 0
    const manifest = { exists: true, sha256: 'abc', byte_size: 10, mode: null, snapshot_id: null }
    const changePage: ChangePage = {
      items: [
        {
          change_id: 'chg_1',
          task_run_id: 'task_m08',
          tool_execution_id: 'tc_1',
          workspace_sequence: 1,
          path: 'src/m08.ts',
          operation: 'modify',
          origin: 'tool',
          related_change_ids: [],
          before: manifest,
          after: manifest,
          effect_state: 'recorded',
          coverage: 'full',
          omission_reason: null,
          review_state: 'unreviewed',
          row_version: 1,
          restore_support: 'supported',
          restore_reason: null,
          added_lines: 2,
          removed_lines: 1,
        },
      ],
      next_cursor: null,
      view_digest: 'vd_1',
      uncovered_commands: 0,
      coverage_message: '',
      empty_message: null,
    }
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.endsWith('/capabilities')) {
          return Response.json({
            workspace_id: 'ws_m08',
            interaction_protocol_version: 1,
            execution_ready: true,
            features: { chat: { available: true } },
            limits: { text_chars: 8000 },
          })
        }
        if (url.includes('/snapshot')) {
          return Response.json({
            session: {
              session_id: 'ses_m08',
              lifecycle: 'active',
              health: 'ok',
              current_task_run_id: null,
              created_at: '2026-04-12T10:00:00Z',
              updated_at: '2026-04-12T10:00:00Z',
              parent_session_id: null,
            },
            stream_epoch: 'ep_1',
            sequence: 1,
            event_cursor: 1,
            draft: null,
            timeline: {
              items: [
                {
                  workspace_id: 'ws_m08',
                  session_id: 'ses_m08',
                  item_id: 'msg_1',
                  kind: 'assistant_message',
                  order_key: [1, 1, 1, 'msg_1'],
                  revision: 1,
                  source: { record_id: 'msg_1' },
                  content: '初始消息',
                  content_ref: null,
                },
              ],
              next_cursor: null,
              has_more: false,
              bytes: 0,
            },
            queue: { items: [], revision: 1, paused: false, active_agent_run_id: null },
            activity_epoch: 'act',
            activity_sequence: 0,
            activities: [],
            acceptance_tasks: [],
          })
        }
        if (url.includes('/events')) {
          return Response.json({ events: [], cursor: 'evt_1' })
        }
        if (url.includes('/state')) {
          return Response.json({
            session: {
              session_id: 'ses_m08',
              lifecycle: 'active',
              health: 'ok',
              current_task_run_id: null,
              created_at: '2026-04-12T10:00:00Z',
              updated_at: '2026-04-12T10:00:00Z',
              parent_session_id: null,
            },
            workflow_runs: [],
            pending_approvals: [],
            tasks: [],
            cursor: 'evt_1',
          })
        }
        if (url.includes('/approvals')) return Response.json({ approvals: [] })
        if (url.includes('/workflow-interactions')) return Response.json({ items: [], next_cursor: null })
        if (url.endsWith('/providers')) return Response.json({ providers: [] })
        if (url.endsWith('/settings')) {
          const settings = { model: { provider_id: 'test', model_id: 'offline' }, generation: null, permission: 'manual' }
          const document = { settings, revision: 1 }
          return Response.json({
            effective: settings,
            sources: {},
            documents: { session: document, workspace: document, global: document },
            permission_presets: [],
          })
        }
        return Response.json({})
      },
    })
    vi.spyOn(client, 'workspaceChanges').mockImplementation(async () => {
      changeReads += 1
      return changePage
    })

    const sync = new SyncStore({ client, token: '' })
    const sidebarStore = new SidebarStore(client)
    const navigation = new NavigationStore('#/chat')
    render(
      <AppShell
        client={client}
        store={sync}
        sidebarStore={sidebarStore}
        navigation={navigation}
        workspaceId="ws_m08"
        selectedSessionId="ses_m08"
        theme="light"
        onThemeChange={() => {}}
        onSelectSession={() => {}}
        onSwitchWorkspace={() => {}}
        onCreateSession={async () => {}}
      />,
    )

    await waitFor(() => expect(screen.getByText('初始消息')).toBeTruthy())

    // 1. Open Changes tab in inspector from chat and focus chat composer textarea
    fireEvent.click(screen.getByRole('button', { name: /面板/ }))
    fireEvent.click(await screen.findByRole('button', { name: /变更/ }))
    await waitFor(() => expect(screen.getByText('src/m08.ts')).toBeTruthy())
    const readsWhileInChat = changeReads
    const composer = document.querySelector('textarea') as HTMLTextAreaElement
    expect(composer).not.toBeNull()
    composer.focus()
    expect(document.activeElement).toBe(composer)

    // 2. Navigate to Settings -> press toggle shortcut twice (must NOT hide inspector or preventDefault)
    fireEvent.click(screen.getByRole('button', { name: '打开设置' }))
    await screen.findByRole('main', { name: '设置' })
    const keyEv = new KeyboardEvent('keydown', {
      code: 'KeyB',
      ...(navigator.userAgent.toUpperCase().includes('MAC')
        ? { altKey: true, metaKey: true }
        : { ctrlKey: true, altKey: true }),
      bubbles: true,
      cancelable: true,
    })
    window.dispatchEvent(keyEv)
    expect(keyEv.defaultPrevented).toBe(false)

    // While backgrounded, zero new inspector changes queries occur, yet chat stream continues updating
    expect(changeReads).toBe(readsWhileInChat)
    act(() => {
      chatSocket?.onmessage?.({
        data: JSON.stringify({
          workspace_id: 'ws_m08',
          session_id: 'ses_m08',
          type: 'reply_delta',
          stream_epoch: 'ep_1',
          sequence: 2,
          message_id: 'msg_2',
          payload: { text: '后台同步新消息' },
        }),
      })
    })
    expect(changeReads).toBe(readsWhileInChat)

    // 3. Return to chat -> inspector STILL open, composer regains focus, background sync message visible,
    // and inspector coalesces recheck upon returning to foreground
    fireEvent.click(screen.getByRole('button', { name: '返回对话' }))
    await waitFor(() => expect(screen.getByText('后台同步新消息')).toBeTruthy())
    await waitFor(() => expect(changeReads).toBeGreaterThan(readsWhileInChat))
    const aside = document.querySelector('aside[aria-label="执行面板"]') as HTMLElement
    expect(aside.hidden).toBe(false)
    expect(document.activeElement).toBe(document.querySelector('textarea'))
  })
})
