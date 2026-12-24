// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { ApiClient } from '../api/client'
import { TaskPlanStore } from '../state/taskPlan'
import type { SyncStore } from '../state/sync'
import { renderToStaticMarkup } from 'react-dom/server'
import type {
  SessionOwnershipWire,
  TaskPlanCandidateWire,
  TaskPlanViewWire,
  TaskPlanFrozenPlanWire,
} from '../api/types'
import { ExecutionOwnershipCard, PlanAdjustmentCard, PlanningUsageDetails, TaskPlanPanel } from './TaskPlanPanel'

afterEach(cleanup)

const candidate: TaskPlanCandidateWire = {
  parent_run_id: 'wrun_1',
  base_revision_id: 'wrev_1',
  expected_parent_row_version: 4,
  past_node_ids: ['work'],
  added_node_ids: ['fix'],
  removed_node_ids: [],
  changed_node_ids: ['audit'],
  origin: 'replan',
  reason: '节点发现新证据，建议调整尚未开始的工作',
  review_blocking: false,
  source_hash: 'ab'.repeat(32),
  settings_digest: 'cd'.repeat(32),
  stable: true,
  digest: 'ef'.repeat(32),
}

describe('plan adjustment card', () => {
  it('shows reason, locked past, and pending confirmation without OCC or JSON', () => {
    const html = renderToStaticMarkup(<PlanAdjustmentCard candidate={candidate} />)
    expect(html).toContain('计划调整')
    expect(html).toContain('节点发现新证据')
    expect(html).toContain('已执行锁定 1 个')
    expect(html).toContain('新增 fix')
    expect(html).toContain('任务变更 audit')
    expect(html).toContain('待确认')
    expect(html).not.toContain('expected_parent_row_version')
    expect(html).not.toContain('处理待处理信号')
  })

  it('explains draining when the pause has not settled', () => {
    const html = renderToStaticMarkup(
      <PlanAdjustmentCard candidate={{ ...candidate, stable: false }} />,
    )
    expect(html).toContain('暂停完成后可应用修改')
  })
})

const ownership: SessionOwnershipWire = {
  role: 'node',
  issues: [],
  node_run_id: 'nrun_1',
  node_id: 'work',
  node_status: 'running',
  node_attempt: 1,
  workflow_run_id: 'wrun_abc12345',
  workflow_status: 'running',
  root_task_run_id: 'task_root',
  root_session_id: 'ses_root',
  plan: { mode: 'frozen', origin: 'initial', planning_binding_id: 'wplan_1', draft_id: 'wd_1', draft_version: 3 },
}

const frozenPlan: TaskPlanFrozenPlanWire = {
  mode: 'frozen',
  origin: 'initial',
  planning_binding_id: 'wplan_1',
  draft_id: 'wd_1',
  draft_version: 3,
  source: {
    workflow_definition_id: 'wf_1',
    name: '计算器交付',
    description: '',
    tags: [],
    origin: 'user',
    input_contract: { kind: 'TaskContract', version: 1 },
    required_outputs: [],
    edges: [],
    default_budget: {
      max_agent_generation_requests: 10,
      default_node_max_agent_generation_requests: 3,
      admission_timeout_seconds: 300,
      max_concurrency: 1,
    },
    nodes: [
      {
        node_id: 'work',
        agent_definition_ref: { definition_id: 'd', version_id: 'v1', content_hash: 'aa' },
        task_contract: { objective: '实现计算器并测试', scope: [], constraints: [], source_refs: [] },
        input_bindings: [],
        output_contracts: [],
        access_mode: 'read',
        conversation_scope: 'isolated',
        tool_requirements: null,
        max_agent_generation_requests: null,
      },
    ],
  },
  node_metadata: {},
}

describe('execution ownership card', () => {
  it('names the node, owning run and frozen plan, and offers the return entry', () => {
    const html = renderToStaticMarkup(
      <ExecutionOwnershipCard ownership={ownership} plan={frozenPlan} onReturnToRoot={() => {}} />,
    )
    expect(html).toContain('工作流执行节点 · work')
    expect(html).toContain('wrun_abc'.slice(-8))
    expect(html).toContain('执行依据：冻结计划 v3')
    expect(html).toContain('实现计算器并测试')
    expect(html).not.toContain('主对话后续的重规划不会改写本节点的执行依据')
    expect(html).toContain('返回主对话')
    expect(html).not.toContain('未生成计划')
  })

  it('explains direct published runs without claiming a missing plan', () => {
    const direct: TaskPlanFrozenPlanWire = { ...frozenPlan, mode: 'direct', source: null, draft_version: null }
    const html = renderToStaticMarkup(
      <ExecutionOwnershipCard ownership={ownership} plan={direct} onReturnToRoot={null} />,
    )
    expect(html).toContain('已发布工作流')
    expect(html).not.toContain('冻结计划')
    expect(html).not.toContain('返回主对话')
  })

  it('surfaces incomplete ownership as explicit hints', () => {
    const broken: SessionOwnershipWire = {
      ...ownership,
      issues: ['frozen_draft_missing'],
    }
    const html = renderToStaticMarkup(
      <ExecutionOwnershipCard ownership={broken} plan={frozenPlan} onReturnToRoot={null} />,
    )
    expect(html).toContain('归属提示')
    expect(html).toContain('冻结的计划草稿已不可读')
  })
})

describe('planning usage', () => {
  const usage = {
    attempts: 2,
    total_tokens: 20,
    availability: 'available' as const,
  }

  it('shows independently reported cost coverage and currency groups', () => {
    const html = renderToStaticMarkup(<PlanningUsageDetails usage={{
      ...usage,
      reported_cost: {
        schema_version: 1, availability: 'partial', observed_requests: 1, expected_requests: 2,
        amounts: [{ currency: 'USD', source: 'provider', amount_minor: 3, observed_requests: 1 }],
      },
    }} />)
    expect(html).toContain('20 tokens')
    expect(html).toContain('已知费用下界')
    expect(html).toContain('1/2')
    expect(html).toContain('USD 3 最小货币单位')
    expect(html).not.toContain('服务商报告费用')
  })

  it('shows complete mixed currency evidence even when token usage is unavailable', () => {
    const html = renderToStaticMarkup(<PlanningUsageDetails usage={{
      ...usage, availability: 'unavailable', total_tokens: null,
      reported_cost: {
        schema_version: 1, availability: 'complete', observed_requests: 2, expected_requests: 2,
        amounts: [
          { currency: 'EUR', source: 'provider', amount_minor: 8, observed_requests: 1 },
          { currency: 'USD', source: 'provider', amount_minor: 3, observed_requests: 1 },
        ],
      },
    }} />)
    expect(html).toContain('用量不可用')
    expect(html).toContain('服务商报告费用')
    expect(html).toContain('EUR 8 最小货币单位')
    expect(html).toContain('USD 3 最小货币单位')
  })

  it('requires reported cost coverage', () => {
    const html = renderToStaticMarkup(<PlanningUsageDetails usage={usage} />)
    expect(html).toContain('费用不可用')
  })
})

it('lists multiple candidates and only reads the selected draft', async () => {
  const view: TaskPlanViewWire = {
    binding: null, draft: null, version: null, operations: [], run: null, candidate: null,
    draft_options: [
      { binding_id: 'plan_1', draft_id: 'draft_1', mode: 'initial', parent_run_id: null },
      { binding_id: 'plan_2', draft_id: 'draft_2', mode: 'repair', parent_run_id: 'run_2' },
    ],
    execution: {
      allowed: false, blockers: ['select_plan'], digest: null, draft_id: null,
      draft_version: null, frozen_selections: [],
    },
    control: {
      state: 'none', allowed_intents: [], hint: '', resume_available: false,
      cancel_available: false, start_available: false, repair_available: false, allowed_actions: [],
      target: {
        workflow_run_id: null, run_status: null, run_row_version: null, pause_requested: false,
        planning_operation_id: null, binding_id: null, binding_mode: null, draft_id: null,
        draft_version: null, execution_digest: null,
      },
    },
    allowed_actions: [], ownership: null, plan: null,
  }
  const detail = vi.fn(async () => ({
    draft: { draft: { row_version: 3, source: frozenPlan.source } },
    version: null,
  }))
  const client = {
    taskPlanView: async () => view,
    taskPlanDraftDetail: detail,
  } as unknown as ApiClient
  const store = new TaskPlanStore(client, 'ws_test', 'ses_test')
  await store.refresh()
  render(<TaskPlanPanel store={store} client={client} syncStore={{} as SyncStore}
    connection="live" showRun={false} onPreferRun={() => {}} />)

  expect(screen.getByText('选择要查看的计划')).toBeTruthy()
  expect(screen.queryByText('未生成计划')).toBeNull()
  expect(detail).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('计划候选'), { target: { value: 'plan_2' } })
  expect(await screen.findByText('计算器交付 · v3')).toBeTruthy()
  expect(detail).toHaveBeenCalledExactlyOnceWith('ws_test', 'ses_test', 'draft_2')
})
