// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../api/client'
import type { AgentDefinitionViewWire, AgentPresetCatalogWire } from '../api/types'
import { AgentSettingsSection } from './settings/AgentSettingsSection'

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
}

const presets: AgentPresetCatalogWire = {
  presets: [
    { definition_id: 'builtin_general', role: 'general', name: 'General', description: '通用执行', access: 'write', available: true, preference: null, preference_source: 'inherit_session' },
    { definition_id: 'builtin_explore', role: 'explore', name: 'Explore', description: '只读探查', access: 'read', available: true, preference: null, preference_source: 'inherit_session' },
    { definition_id: 'builtin_review', role: 'review', name: 'Review', description: '只读审查', access: 'read', available: false, preference: null, preference_source: 'inherit_session' },
  ],
  revision: 3,
}

const defs: AgentDefinitionViewWire[] = [
  {
    definition_id: 'alpha_reader',
    origin: 'user',
    source_revision: 2,
    source_hash: null,
    revoked: false,
    desired_ahead_of_published: true,
    source: {
      definition_id: 'alpha_reader',
      name: 'Alpha Reader',
      description: '读取分析',
      role_prompt: 'Read carefully.',
      skill_version_ids: [],
      tool_requirements: [{ name: 'bash', requirement: 'required' }],
      access_mode_ceiling: 'write',
      max_agent_generation_requests: null,
      model_selection: { provider_id: 'demo', model_id: 'next' },
      derived_from_version_id: null,
      derived_from_definition_id: null,
      derived_from_source_hash: null,
    },
    head: { workspace_id: 'ws_1', definition_id: 'alpha_reader', version_id: 'adev_1', source_revision: 2, source_hash: 'a'.repeat(64), enabled: true, row_version: 2 },
    published_version: {
      workspace_id: 'ws_1',
      version_id: 'adev_0',
      version: 1,
      origin: 'user',
      source_revision: 1,
      content_hash: 'b'.repeat(64),
      created_at: '2026-12-01T00:00:00Z',
      source: {
        definition_id: 'alpha_reader',
        name: 'Alpha Reader',
        description: '读取分析',
        role_prompt: 'Read carefully.',
        skill_version_ids: [],
        tool_requirements: [],
        access_mode_ceiling: 'read',
        max_agent_generation_requests: null,
        model_selection: 'invoking_active',
        derived_from_version_id: null,
        derived_from_definition_id: null,
        derived_from_source_hash: null,
      },
    },
  },
  {
    definition_id: 'beta_helper',
    origin: 'user',
    source_revision: 3,
    source_hash: null,
    revoked: false,
    desired_ahead_of_published: false,
    source: {
      definition_id: 'beta_helper',
      name: 'Beta Helper',
      description: '辅助助手',
      role_prompt: 'Assist.',
      skill_version_ids: [],
      tool_requirements: [],
      access_mode_ceiling: 'read',
      max_agent_generation_requests: null,
      model_selection: 'invoking_active',
      derived_from_version_id: null,
      derived_from_definition_id: null,
      derived_from_source_hash: null,
    },
    head: { workspace_id: 'ws_1', definition_id: 'beta_helper', version_id: 'adev_2', source_revision: 3, source_hash: 'c'.repeat(64), enabled: false, row_version: 1 },
    published_version: null,
  },
]

describe('08.2 AgentSettingsSection regression', () => {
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

  it('finds available readonly assistants without opening forms, organizes pre-publish diff, and protects switching with unsaved changes', async () => {
    const user = userEvent.setup()
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        if (url.includes('/agent-presets')) return json(presets)
        if (url.includes('/catalog/agent-definitions')) return json({ agent_definitions: defs })
        if (url.includes('/catalog/providers')) return json({ providers: [], active_model: null })
        if (url.includes('/catalog/skills')) return json({ skills: [] })
        if (url.includes('/catalog/tools')) return json({ tools: [{ name: 'bash', description: 'run' }] })
        return json({})
      },
    })

    await act(async () => {
      root.render(<AgentSettingsSection client={api} workspaceId="ws_1" workspaceName="Demo 工程" connection="live" />)
    })

    // 1. Available readonly assistant is highlighted and filterable without opening edit forms.
    await waitFor(() => screen.getByText(/可用只读：项目探索/))
    expect(screen.queryByLabelText('自定义 Agent 名称')).toBeNull()
    expect(screen.queryByLabelText('角色提示词')).toBeNull()

    await user.click(screen.getByRole('button', { name: '可用只读助手' }))
    expect(screen.getByText('项目探索')).toBeDefined()
    expect(screen.queryByText('通用助手')).toBeNull()
    expect(screen.queryByText('代码审查')).toBeNull()

    // 2. Detail view separates draft/publish/enable status and groups pre-publish diff.
    expect(screen.getByText('草稿领先于已发布版本（需发布后对外生效）')).toBeDefined()
    expect(screen.getByText('已发布 v1')).toBeDefined()
    expect(screen.getByText('已启用（保存即可用）')).toBeDefined()

    const diffAside = screen.getByLabelText('版本差异')
    expect(diffAside.textContent).toContain('新增权限')
    expect(diffAside.textContent).toContain('权限扩大：只读 → 可写（读写）')
    expect(diffAside.textContent).toContain('工具权限变更：bash(必须)')
    expect(diffAside.textContent).toContain('模型变化')
    expect(diffAside.textContent).toContain('继承当前模型 → demo / next')
    expect(diffAside.textContent).toContain('受影响使用方')
    expect(diffAside.textContent).toContain('已启用的本项目对话与工作流节点')

    // 3. Enter edit, modify a field, and verify switch protection preserves edits unless confirmed.
    await user.click(screen.getByRole('button', { name: '进入编辑' }))
    const descInput = screen.getByLabelText('描述') as HTMLTextAreaElement
    await user.clear(descInput)
    await user.type(descInput, '已编辑的新描述')

    const defSelect = screen.getByLabelText('当前 Agent 定义') as HTMLSelectElement
    await user.selectOptions(defSelect, 'beta_helper')
    await screen.findByRole('heading', { name: 'Agent 编辑尚未保存' })
    await user.click(screen.getByRole('button', { name: '留在此页' }))
    expect(defSelect.value).toBe('alpha_reader')
    expect((screen.getByLabelText('描述') as HTMLTextAreaElement).value).toBe('已编辑的新描述')

    // Confirm switch -> changes to beta_helper and exits edit form.
    await user.selectOptions(defSelect, 'beta_helper')
    await screen.findByRole('heading', { name: 'Agent 编辑尚未保存' })
    await user.click(screen.getByRole('button', { name: '放弃修改' }))
    await waitFor(() => expect(defSelect.value).toBe('beta_helper'))
    expect(screen.queryByLabelText('描述')).toBeNull()
  })
})
