// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../../api/client'
import { NavigationStore } from '../../state/navigation'
import { PreferenceProfilePage } from '../PreferenceProfilePage'
import { WorkspaceKnowledgePage } from '../knowledge/WorkspaceKnowledgePage'

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
}

describe('05.1 Profile and 05.2 Preferences regression', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
  })

  it('05.1: shows workspace identity once when embedded, invites one goal on empty profile, saves without blank items, and guards dirty leave', async () => {
    const user = userEvent.setup()
    const savedBodies: Record<string, unknown>[] = []
    let storedProfile: Record<string, unknown> | null = null
    let revision = 0
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        const method = (init?.method ?? 'GET').toUpperCase()
        if (url.includes('/v1/workspaces')) {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'Demo 项目', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.includes('/v1/management/profile') && method === 'GET') {
          return json({ profile: storedProfile, revision })
        }
        if (url.includes('/v1/management/profile-save') && method === 'POST') {
          const body = JSON.parse(String(init?.body)) as { profile: Record<string, unknown> }
          savedBodies.push(body)
          storedProfile = body.profile
          revision += 1
          return json({ value: { status: 'saved', revision } })
        }
        if (url.includes('/v1/management/preferences')) {
          return json({ document: { revision: 1, entries: [] }, history: [] })
        }
        return json({})
      },
    })
    const navigation = new NavigationStore('#/knowledge/profile')

    await act(async () => {
      root.render(
        <WorkspaceKnowledgePage
          client={api}
          workspaceId="ws_1"
          section="profile"
          connected
          registerGuard={navigation.registerDirtyGuard}
          onNavigate={() => {}}
          onBack={() => {}}
        />,
      )
    })

    const goalInput = await screen.findByLabelText('先补一句项目目标')
    // Workspace identity appears only once in PageScaffold, not duplicated in PreferenceProfilePage.
    expect(screen.getAllByText(/Demo 项目/)).toHaveLength(1)
    expect(screen.queryByLabelText('新增技术栈')).toBeNull()

    await user.type(goalInput, '保持全量测试通过')
    expect(screen.getByText('有未保存修改')).toBeDefined()

    // Dirty leave guard triggers before leaving.
    const blocked = navigation.navigate({ kind: 'chat' })
    await screen.findByRole('heading', { name: '项目画像有未保存修改' })
    await user.click(screen.getByRole('button', { name: '留在此页' }))
    expect(await blocked).toBe(false)

    await user.click(screen.getByRole('button', { name: '保存项目画像' }))
    await waitFor(() => expect(savedBodies).toHaveLength(1))
    expect(savedBodies[0]!.profile).toEqual({
      name: 'Demo 项目',
      summary: null,
      tech_stack: [],
      goals: ['保持全量测试通过'],
      constraints: [],
      conventions: [],
    })
    // Returns to read-only summary showing only the filled goal.
    await waitFor(() => expect(screen.getByLabelText('项目画像只读摘要')).toBeDefined())
    expect(screen.getByText('保持全量测试通过')).toBeDefined()
    expect(screen.queryByText('技术栈')).toBeNull()
  })

  it('05.2: separates zero state, empty filter state, override explanation, exact ID search, and scope choice', async () => {
    const user = userEvent.setup()
    let entriesWorkspace = [] as unknown[]
    let entriesGlobal = [] as unknown[]
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        if (url.includes('/v1/workspaces')) {
          return json({ items: [{ workspace_id: 'ws_1', display_name: 'Demo 项目', path: '/tmp', available: true, last_used_at: null, git_root: null }], revision: 1 })
        }
        if (url.includes('/v1/management/profile')) return json({ profile: null, revision: 0 })
        if (url.includes('/v1/management/preferences') && url.includes('scope=workspace')) {
          return json({ document: { revision: 1, entries: entriesWorkspace }, history: [] })
        }
        if (url.includes('/v1/management/preferences') && url.includes('scope=global')) {
          return json({ document: { revision: 1, entries: entriesGlobal }, history: [] })
        }
        return json({})
      },
    })

    // 1. Zero state: shows example & 添加偏好, no filter empty noise.
    await act(async () => {
      root.render(<PreferenceProfilePage client={api} workspaceId="ws_1" focus="preferences" embedded connected />)
    })
    await waitFor(() => screen.getByText(/还没有行为偏好规则/))
    expect(screen.getByText(/示例：/)).toBeDefined()
    expect(screen.queryByText(/没有匹配项/)).toBeNull()
    expect(screen.queryByLabelText('搜索规则')).toBeNull()

    // Confirm global vs workspace choice inside editor dialog before adding.
    await user.click(screen.getByRole('button', { name: '添加偏好' }))
    expect(screen.getByText(/作用范围（添加前请确认）/)).toBeDefined()
    await user.click(screen.getByLabelText('所有工作区（全局）'))
    expect(screen.getByText(/全局规则会影响所有工作区/)).toBeDefined()
    expect(screen.getByRole('button', { name: '添加到全局' })).toBeDefined()
    await user.click(screen.getByRole('button', { name: '取消' }))

    // 2. Non-empty with conflicting workspace & global rules.
    entriesWorkspace = [{ preference_id: 'pref_ws_1', statement: '先给结论', scope: 'workspace', status: 'active', revision: 1, updated_at: '2026-12-01' }]
    entriesGlobal = [{ preference_id: 'pref_gl_1', statement: '先给结论', scope: 'global', status: 'active', revision: 1, updated_at: '2026-12-01' }]
    await user.click(screen.getByRole('button', { name: '刷新' }))
    await waitFor(() => screen.getByText(/当前工作区规则会覆盖全局规则/))
    expect(screen.getByText(/已被工作区规则覆盖/)).toBeDefined()
    expect(screen.getByText(/覆盖同名全局规则/)).toBeDefined()

    // 3. Exact ID lookup & empty filter state + clear filter.
    const search = screen.getByLabelText('搜索规则')
    await user.type(search, 'pref_gl_1')
    expect(screen.getByText(/ID 精确匹配/)).toBeDefined()
    await user.clear(search)
    await user.type(search, 'no-such-rule')
    expect(screen.getByText(/没有匹配项/)).toBeDefined()
    await user.click(screen.getByRole('button', { name: '清空筛选' }))
    await waitFor(() => expect(screen.queryByText(/没有匹配项/)).toBeNull())
  })
})
