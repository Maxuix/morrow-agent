// @vitest-environment jsdom
import { cleanup, render, screen, within } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, expectTypeOf, it, vi } from 'vitest'
import directoryWire from '../../../tests/fixtures/session-directory-wire.json'
import { ApiClient } from '../api/client'
import type { ApprovalWire, SessionWire, SessionsPageWire } from '../api/types'
import { SidebarStore } from '../state/sidebar'
import { SessionRow, WorkspaceSidebar, sessionTitle } from './Sidebar'

afterEach(cleanup)

const store = new SidebarStore(new ApiClient({baseUrl: '', token: ''}), {storage: null})

const base: SessionWire = {
  session_id: 'ses_0f2a6c9b1d4e4877a3c5f0e9d2b84a17',
  lifecycle: 'active',
  health: 'ok',
  created_at: '2026-09-08T10:20:30Z',
  updated_at: '2026-09-08T10:20:30Z',
  current_task_run_id: null,
  parent_session_id: null,
}

describe('sidebar session rows', () => {
  it('consumes the scoped directory fixture and tolerates additive fields and older rows', async () => {
    type FixtureRow = typeof directoryWire.first.sessions[number]
    expectTypeOf<keyof FixtureRow>().toEqualTypeOf<keyof SessionWire>()
    expectTypeOf<FixtureRow['metadata']>().toEqualTypeOf<NonNullable<SessionWire['metadata']>>()
    expectTypeOf<keyof typeof directoryWire.first>().toEqualTypeOf<Exclude<keyof SessionsPageWire, 'order_digest'>>()

    const first = directoryWire.first.sessions[0]
    const olderRow = {...base, session_id: 'ses_legacy', execution_status: 'future_state'}
    const pages = [
      {...directoryWire.first, sessions: [{...first, future_display_label: 'fixture only'}, olderRow]},
      directoryWire.empty,
      directoryWire.unavailable,
    ]
    const requests: string[] = []
    const client = new ApiClient({baseUrl: '', token: '', fetchImpl: async input => {
      requests.push(String(input))
      return Response.json(pages.shift(), {status: requests.length === 3 ? 503 : 200})
    }})
    const sidebar = new SidebarStore(client, {storage: null})
    await sidebar.refreshWorkspace('ws_a')
    const {sessions, nextCursor} = sidebar.getState()
    expect(nextCursor.ws_a).toBe('1')
    expect(sessions.ws_a.map(sessionTitle)).toEqual(['Directory api_key=<redacted>', '新对话'])
    const rows = sessions.ws_a.map(session => renderToStaticMarkup(
      <SessionRow workspaceId="ws_a" session={session} current={false} store={sidebar} onOpen={() => {}}/>,
    ))
    expect(rows[0]).toContain('Directory api_key=&lt;redacted&gt;')
    expect(rows[0]).toContain('已置顶')
    expect(rows[0]).not.toContain('fixture only')
    expect(rows[1]).not.toContain('future_state')

    expect(await client.searchSessions('ws_a', '', false, '1')).toEqual(directoryWire.empty)
    expect(requests[1]).toContain('/v1/workspaces/ws_a/sessions?')
    expect(requests[1]).toContain('cursor=1')
    await sidebar.refreshWorkspace('ws_a')
    expect(sidebar.getState().errors.ws_a).toBe('会话列表加载失败')
    expect(sidebar.getState().sessions.ws_a).toEqual(sessions.ws_a)
  })

  it('renders one truncating line anchored by workspace and session id', () => {
    const html = renderToStaticMarkup(
      <SessionRow workspaceId="ws_a" session={{...base, metadata: {title: '重构侧栏工作区布局', pinned: false, revision: 2}}}
        current store={store} onOpen={() => {}}/>,
    )
    expect(html).toContain(`data-session-row="ws_a:${base.session_id}"`)
    expect(html).toContain('aria-current="true"')
    expect(html).toContain('is-current')
    expect(html).toContain('重构侧栏工作区布局')
    expect(html).toContain('sess-title')
  })

  it('marks pin, running and unhealthy states beyond color alone', () => {
    const html = renderToStaticMarkup(
      <SessionRow workspaceId="ws_a" session={{
        ...base,
        metadata: {title: '定位当前策略', pinned: true, revision: 1},
        current_task_run_id: 'task_1',
        execution_status: 'running',
      }} current={false} store={store} onOpen={() => {}}/>,
    )
    expect(html).toContain('已置顶')
    expect(html).toContain('aria-label="运行中"')
    expect(html).toContain('dot-run')
  })

  it('dims archived rows and explains attention state in the tooltip', () => {
    const html = renderToStaticMarkup(
      <SessionRow workspaceId="ws_a" session={{...base, lifecycle: 'archived', health: 'needs_recovery'}}
        current={false} store={store} onOpen={() => {}}/>,
    )
    expect(html).toContain('is-archived')
    expect(html).toContain('已归档')
    expect(html).toContain('待恢复')
    expect(html).toContain('恢复对话')
  })

  it.each([['needs_recovery', '待恢复'], ['quarantined', '已隔离'], ['read_only', '只读']] as const)(
    'uses one highest-priority dot when %s and blocked overlap', (health, label) => {
      const html = renderToStaticMarkup(<SessionRow workspaceId="ws_a"
        session={{...base, health, execution_status:'blocked'}} current={false} store={store} onOpen={() => {}}/>)
      expect(html.match(/class="sess-dot /g)).toHaveLength(1)
      expect(html).toContain(`aria-label="${label}"`)
      expect(html).not.toContain(health)
    },
  )

  it('uses a readable default for untitled sessions', () => {
    expect(sessionTitle(base)).toBe('新对话')
    expect(sessionTitle({...base, metadata: {title: '有名字', pinned: false, revision: 1}})).toBe('有名字')
  })
})

it('counts an isolated workflow approval once on its origin and leaf rows', async () => {
  const root = {...base, session_id:'ses_root', metadata:{title:'主会话', pinned:false, revision:1}}
  const leaf = {...root, session_id:'ses_leaf', metadata:{...root.metadata, title:'隔离会话'}}
  const sidebar = new SidebarStore({
    workspaces: async () => ({items:[{workspace_id:'ws_a', display_name:'A', path:'/tmp/a', available:true}]}),
    searchSessions: async () => ({sessions:[root, leaf], next_cursor:null}),
  } as unknown as ApiClient, {storage:null})
  await sidebar.loadAll()
  const approval = {session_id:'ses_leaf', origin_session_id:'ses_root', approval_id:'approval_1'} as ApprovalWire
  const sameSession = {...approval, approval_id:'approval_2', session_id:'ses_root'}
  render(<WorkspaceSidebar store={sidebar} activeWorkspaceId="ws_a" activeSessionId={null}
    connection="live" pendingApprovals={[approval, {...approval}, sameSession]}
    location={{kind:'chat'}} onNavigate={() => {}} onSelectSession={() => {}}
    onCreateSession={async () => {}} onCollapse={() => {}} onSwitchWorkspace={() => {}}/>)
  expect(within(screen.getByRole('button', {name:/主会话/})).getByLabelText('2 个待审批').textContent).toBe('2')
  expect(within(screen.getByRole('button', {name:/隔离会话/})).getByLabelText('1 个待审批').textContent).toBe('1')
})

it('shows the last updated date in the session tooltip', () => {
  const html = renderToStaticMarkup(
    <SessionRow workspaceId="ws_a" session={{...base, updated_at:'2026-11-18T10:20:30Z'}}
      current={false} store={store} onOpen={() => {}}/>,
  )
  expect(html).toContain('11-18')
})

it('does not pre-fetch sessionActions for sidebar rows on mount', async () => {
  const sessionActions = vi.fn()
  const sidebar = new SidebarStore({
    workspaces: async () => ({ items: [
      { workspace_id: 'ws_a', display_name: 'A', path: '/tmp/a', available: true },
      { workspace_id: 'ws_b', display_name: 'B', path: '/tmp/b', available: true },
    ] }),
    searchSessions: async (wid: string) => ({
      sessions: [{ ...base, session_id: `${wid}_s1` }, { ...base, session_id: `${wid}_s2` }],
      next_cursor: null,
    }),
    sessionActions,
  } as unknown as ApiClient, { storage: null })
  await sidebar.loadAll()
  render(<WorkspaceSidebar store={sidebar} activeWorkspaceId="ws_a" activeSessionId={null}
    connection="live" pendingApprovals={0} location={{ kind: 'chat' }} onNavigate={() => {}}
    onSelectSession={() => {}} onCreateSession={async () => {}} onCollapse={() => {}} onSwitchWorkspace={() => {}} />)
  expect(sessionActions).not.toHaveBeenCalled()
})

it('renders cross-workspace search progress, global no-match only when clean, and orderStale banner', async () => {
  vi.useFakeTimers()
  try {
    let releaseB!: () => void
    const sidebar = new SidebarStore({
      workspaces: async () => ({
        items: [
          { workspace_id: 'ws_a', display_name: 'A', path: '/tmp/a', available: true },
          { workspace_id: 'ws_b', display_name: 'B', path: '/tmp/b', available: true },
        ],
        revision: 1,
      }),
      searchSessions: async (wid: string, q: string) => {
        if (q === 'none' && wid === 'ws_b') {
          await new Promise<void>(resolve => { releaseB = resolve })
        }
        return { sessions: [], next_cursor: null }
      },
    } as unknown as ApiClient, { storage: null })
    await sidebar.loadAll()
    render(<WorkspaceSidebar store={sidebar} activeWorkspaceId="ws_a" activeSessionId={null}
      connection="live" pendingApprovals={0} location={{ kind: 'chat' }} onNavigate={() => {}}
      onSelectSession={() => {}} onCreateSession={async () => {}} onCollapse={() => {}} onSwitchWorkspace={() => {}} />)

    sidebar.setSearch('none')
    await vi.advanceTimersByTimeAsync(300)
    await vi.waitFor(() => expect(screen.getByText('已查询 1/2 个项目')).toBeDefined())
    expect(screen.queryByText('无匹配会话')).toBeNull()
    releaseB()
    await vi.waitFor(() => expect(screen.getByText('无匹配会话')).toBeDefined())
  } finally {
    vi.useRealTimers()
  }
})

it('renders orderStale banner 列表已更新 and keeps 在列表中定位 when active session moves off window', async () => {
  const firstWin = Array.from({ length: 10 }, (_, i) => ({
    ...base,
    session_id: `ses_${i}`,
    metadata: { title: `S${i}`, pinned: false, revision: 1 },
  }))
  const sidebar = new SidebarStore({
    workspaces: async () => ({
      items: [{ workspace_id: 'ws_a', display_name: 'A', path: '/tmp/a', available: true }],
      revision: 1,
    }),
    searchSessions: async (_ws: string, _q: string, _arch: boolean, cursor?: string, _inc?: boolean, _limit = 100, opts?: { includeOrderDigest?: boolean }) => {
      if (!cursor && opts?.includeOrderDigest) {
        return {
          sessions: [{ ...base, session_id: 'ses_new_top', metadata: { title: '新置顶', pinned: true, revision: 1 } }, ...firstWin.slice(0, 9)],
          next_cursor: '1000',
          order_digest: 'd2',
        }
      }
      return { sessions: firstWin, next_cursor: '1000' }
    },
  } as unknown as ApiClient, { storage: null })
  await sidebar.loadAll()
  render(<WorkspaceSidebar store={sidebar} activeWorkspaceId="ws_a" activeSessionId="ses_9"
    connection="live" pendingApprovals={0} location={{ kind: 'chat' }} onNavigate={() => {}}
    onSelectSession={() => {}} onCreateSession={async () => {}} onCollapse={() => {}} onSwitchWorkspace={() => {}} />)

  await sidebar.moveWindow('ws_a', 'older')
  await vi.waitFor(() => expect(screen.getByText('列表已更新')).toBeDefined())
  expect(screen.getByRole('button', { name: '在列表中定位' })).toBeDefined()
})
