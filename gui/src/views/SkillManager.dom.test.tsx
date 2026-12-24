// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../api/client'
import { NavigationStore } from '../state/navigation'
import type { ManagedSkill } from '../api/management'
import { SkillCard, SkillManager } from './SkillManager'

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
}

describe('06.2 SkillManager and SkillOperations regression', () => {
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

  it('hides path form and empty pagination on browse, and runs cancelable preview-before-install steps with leave guard', async () => {
    const user = userEvent.setup()
    const actions: Record<string, unknown>[] = []
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        const method = (init?.method ?? 'GET').toUpperCase()
        if (url.includes('/v1/management/skills') && method === 'GET') {
          return json({ skills: [], scope: 'global', binding_digest: 'a'.repeat(64), next_cursor: null })
        }
        if (url.includes('/v1/management/skill-drafts')) {
          return json({ drafts: [], limit: 50, next_cursor: null })
        }
        if (method === 'POST') {
          const body = JSON.parse(String(init?.body)) as Record<string, unknown>
          actions.push(body)
          if (body.action === 'validate') {
            return json({ valid: true, scripts: ['demo.py'], requested_permissions: ['demo-read'], dependencies: ['demo-tool'], tree_digest: 'd'.repeat(64), conflicts: [], errors: [], file_count: 2, total_bytes: 120 })
          }
          return json({ saved: true })
        }
        return json({})
      },
    })
    const navigation = new NavigationStore('#/tools/skills')

    await act(async () => {
      root.render(
        <SkillManager
          client={api}
          scope="global"
          refresh={0}
          mutate={async () => true}
          registerGuard={navigation.registerDirtyGuard}
        />,
      )
    })

    // Browsing shows empty summary without SKILL.md path form or empty pagination.
    await waitFor(() => screen.getByText(/当前全局范围尚未安装 Skill/))
    expect(screen.queryByLabelText('Skill 本地目录')).toBeNull()
    expect(screen.queryByRole('button', { name: '下一页' })).toBeNull()

    // Open independent install step flow.
    await user.click(screen.getByRole('button', { name: '安装技能' }))
    expect(screen.getByLabelText('Skill 来源')).toBeDefined()
    expect(screen.getByText(/所有项目均可选用，但默认不在本项目自动启用/)).toBeDefined()

    // Cancel BEFORE preview closes wizard without API calls.
    await user.click(screen.getByRole('button', { name: '取消' }))
    expect(screen.queryByLabelText('Skill 本地目录')).toBeNull()
    expect(actions).toHaveLength(0)

    // Reopen, fill path, preview (validate only -> does NOT install).
    await user.click(screen.getByRole('button', { name: '安装技能' }))
    await user.type(screen.getByLabelText('Skill 本地目录'), '/tmp/my-skill')
    await user.click(screen.getByRole('button', { name: '校验目录与预览' }))
    await waitFor(() => screen.getByText(/仅完成预览校验，尚未安装/))
    for (const label of ['demo.py', 'demo-read', 'demo-tool']) expect(screen.getByText(label)).toBeDefined()
    expect(actions.map(a => a.action)).toEqual(['validate'])

    // Leave guard protects dirty install wizard.
    const blocked = navigation.navigate({ kind: 'chat' })
    await screen.findByRole('heading', { name: 'Skill 安装草稿尚未完成' })
    await user.click(screen.getByRole('button', { name: '留在此页' }))
    expect(await blocked).toBe(false)

    // Cancel AFTER preview does NOT install.
    await user.click(screen.getByRole('button', { name: '取消安装' }))
    expect(screen.queryByLabelText('Skill 本地目录')).toBeNull()
    expect(actions.map(a => a.action)).toEqual(['validate'])

    // Confirm install explicitly keeps disabled default.
    await user.click(screen.getByRole('button', { name: '安装技能' }))
    await user.type(screen.getByLabelText('Skill 本地目录'), '/tmp/my-skill')
    await user.click(screen.getByRole('button', { name: '校验目录与预览' }))
    await user.click(await screen.findByRole('button', { name: '确认安装此版本' }))
    await waitFor(() => expect(actions.map(a => a.action)).toEqual(['validate', 'validate', 'install']))
  })

  it('21-04/05 shows the saved binding after an unsaved selection or failed pin', async () => {
    const ids = ['skv_11111111', 'skv_22222222']
    const item = {
      enabled: true,
      status: { skill_id: 'wave', name: 'Wave', availability: 'available', binding: { pinned_version_id: ids[0] } },
      versions: ids.map(version_id => ({ version: { version_id, display_version: '1.0' } })),
      usage: [{ usage_id: 'u1', version_id: ids[0], agent_run_id: 'arun_one', status: 'succeeded' }],
    } as unknown as ManagedSkill
    const user = userEvent.setup()
    await act(async () => root.render(<SkillCard item={item} scope="workspace" digest="test"
      client={{} as ApiClient} mutate={async () => false} onChanged={() => {}} />))
    await user.selectOptions(screen.getByLabelText('Wave版本'), ids[1])
    await user.click(screen.getByText('绑定所选版本'))
    expect(screen.getAllByText('1.0 · 11111111')).toHaveLength(2)
    expect(screen.getByText('succeeded · 11111111 · arun_one')).toBeDefined()
  })
})
