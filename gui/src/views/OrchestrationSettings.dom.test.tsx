// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ApiClient } from '../api/client'
import type { OrchestrationPoliciesWire, OrchestrationPolicyWire } from '../api/types'
import { defaultOrchestrationPolicy, OrchestrationSettings } from './OrchestrationSettings'

const here = dirname(fileURLToPath(import.meta.url))

afterEach(cleanup)

function mockPolicyClient(initial?: Partial<OrchestrationPoliciesWire>) {
  let state: OrchestrationPoliciesWire = {
    global: initial?.global ?? { revision: 2, policies: [] },
    workspace: initial?.workspace ?? { revision: 1, policies: [] },
  }
  const puts: Array<{ policy: OrchestrationPolicyWire; revision: number }> = []
  const client = {
    orchestrationPolicies: vi.fn(async () => state),
    putOrchestrationPolicy: vi.fn(async (policy: OrchestrationPolicyWire, revision: number) => {
      puts.push({ policy, revision })
      const scope = policy.scope
      const updated = { ...policy, revision: state[scope].revision + 1 }
      state = {
        ...state,
        [scope]: {
          revision: state[scope].revision + 1,
          policies: [
            ...state[scope].policies.filter((item) => item.task_matcher !== policy.task_matcher),
            updated,
          ],
        },
      }
      return state
    }),
  } as unknown as ApiClient
  return { client, puts }
}

describe('OrchestrationSettings R7', () => {
  it('shows priority rule directly, localizes choices & task types, and keeps technical IDs in details', async () => {
    const user = userEvent.setup()
    const { client } = mockPolicyClient()
    render(<OrchestrationSettings client={client} />)

    await user.click(screen.getByText('编排策略与自动运行设置'))
    await screen.findByText('当前项目的同类策略优先于全局策略。')

    const taskSelect = screen.getByLabelText('任务类型') as HTMLSelectElement
    const taskLabels = [...taskSelect.options].map((option) => option.textContent)
    expect(taskLabels).toEqual(['所有任务', '功能实现', '重构', '调研', '解释', '诊断', '通用'])

    const multiAgentSelect = screen.getByLabelText('多 Agent') as HTMLSelectElement
    expect([...multiAgentSelect.options].map((o) => o.textContent)).toEqual([
      '按任务建议',
      '优先直接执行',
    ])

    const reviewSelect = screen.getByLabelText('审查要求') as HTMLSelectElement
    expect([...reviewSelect.options].map((o) => o.textContent)).toEqual([
      '按风险与价值',
      '需要审查员',
      '跳过审查员',
    ])

    expect(screen.getByText(/policy_id: default/)).toBeTruthy()
  })

  it('preserves uncommitted edits when switching global vs workspace and saves only to selected scope', async () => {
    const user = userEvent.setup()
    const globalResearch = {
      ...defaultOrchestrationPolicy('global', 'research'),
      review_requirement: 'skip' as const,
      revision: 3,
    }
    const { client, puts } = mockPolicyClient({
      global: { revision: 3, policies: [globalResearch] },
      workspace: { revision: 1, policies: [] },
    })
    const dirtySpy = vi.fn()
    render(<OrchestrationSettings client={client} onDirtyChange={dirtySpy} />)

    await user.click(screen.getByText('编排策略与自动运行设置'))
    await waitFor(() => expect((screen.getByRole('button', { name: /保存策略/ }) as HTMLButtonElement).disabled).toBe(false))

    // Edit workspace '*' without saving.
    await user.selectOptions(screen.getByLabelText('多 Agent'), 'false')
    expect(screen.getByText(/有未保存的策略修改（仅在点击「保存策略」后写入当前项目）/)).toBeTruthy()
    expect(puts).toHaveLength(0)

    // Switch to global -> loads global policy cleanly without writing workspace draft.
    await user.selectOptions(screen.getByLabelText('策略范围'), 'global')
    await user.selectOptions(screen.getByLabelText('任务类型'), 'research')
    expect((screen.getByLabelText('审查要求') as HTMLSelectElement).value).toBe('skip')
    expect((screen.getByLabelText('多 Agent') as HTMLSelectElement).value).toBe('true')
    expect(puts).toHaveLength(0)

    // Save global research -> writes only global scope.
    await user.selectOptions(screen.getByLabelText('审查要求'), 'required')
    await user.click(screen.getByRole('button', { name: '保存策略（全局）' }))
    await waitFor(() => expect(puts).toHaveLength(1))
    expect(puts[0]!.policy.scope).toBe('global')
    expect(puts[0]!.policy.task_matcher).toBe('research')
    expect(puts[0]!.policy.review_requirement).toBe('required')
    expect(puts[0]!.revision).toBe(3)

    // Switch back to workspace '*' -> earlier uncommitted edit is still preserved!
    await user.selectOptions(screen.getByLabelText('策略范围'), 'workspace')
    await user.selectOptions(screen.getByLabelText('任务类型'), '*')
    expect((screen.getByLabelText('多 Agent') as HTMLSelectElement).value).toBe('false')
    expect(screen.getByText(/有未保存的策略修改/)).toBeTruthy()

    // Discard uncommitted edit -> reverts to saved default.
    await user.click(screen.getByRole('button', { name: '放弃未保存修改' }))
    expect((screen.getByLabelText('多 Agent') as HTMLSelectElement).value).toBe('true')
    expect(screen.queryByText(/有未保存的策略修改/)).toBeNull()
  })

  it('uses container-responsive u2-grid without fixed col-span-2 forcing narrow columns', () => {
    for (const file of [
      'OrchestrationSettings.tsx',
      'TemplateDraftGenerator.tsx',
      'AgentPresetsPanel.tsx',
      'AgentInspector.tsx',
    ]) {
      const source = readFileSync(join(here, file), 'utf8')
      expect(source).not.toContain('col-span-2')
      expect(source).not.toContain('grid-cols-2')
      expect(source).not.toContain('grid-cols-3')
    }
    const css = readFileSync(join(here, '../styles/workbench.css'), 'utf8')
    expect(css).toContain('.u2-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(200px, 100%), 1fr)); gap: 12px;')
  })
})
