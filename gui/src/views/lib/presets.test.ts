import { describe, expect, it } from 'vitest'
import {
  formatAgentPresetDisplay,
  formatWorkflowDisplay,
  plannerRiskLabel,
  plannerStartingPointLabel,
  planningTaskTypeLabel,
} from './presets'

describe('preset and workflow localization helpers', () => {
  it('localizes the three built-in agent presets while keeping custom agent names untranslated', () => {
    expect(
      formatAgentPresetDisplay({
        definition_id: 'builtin_general',
        name: 'General',
        description: 'General-purpose agent for researching complex questions.',
      }),
    ).toMatchObject({ title: '通用助手', isBuiltin: true })

    expect(
      formatAgentPresetDisplay({
        definition_id: 'builtin_explore',
        name: 'Explore',
        description: 'Read-only investigator that locates code.',
      }),
    ).toMatchObject({ title: '项目探索', isBuiltin: true })

    expect(
      formatAgentPresetDisplay({
        definition_id: 'builtin_review',
        name: 'Review',
        description: 'Independent read-only verifier.',
      }),
    ).toMatchObject({ title: '代码审查', isBuiltin: true })

    expect(
      formatAgentPresetDisplay({
        definition_id: 'custom_helper',
        name: 'My Custom Helper',
        description: 'Custom English note',
      }),
    ).toEqual({
      title: 'My Custom Helper',
      description: 'Custom English note',
      isBuiltin: false,
    })
  })

  it('localizes built-in workflows only and preserves custom workflow names', () => {
    expect(
      formatWorkflowDisplay({
        workflow_definition_id: 'builtin_direct_workflow',
        origin: 'builtin',
        source: { name: 'Direct', description: 'Run one task in the invoking Session.' },
      }),
    ).toMatchObject({ name: '直接执行', isBuiltin: true })

    expect(
      formatWorkflowDisplay({
        workflow_definition_id: 'builtin_explore_implement_verify',
        origin: 'builtin',
        source: { name: 'Explore Implement Verify', description: 'Minimal editable multi-Agent suggestion.' },
      }),
    ).toMatchObject({ name: '探索、实现与验证', isBuiltin: true })

    expect(
      formatWorkflowDisplay({
        workflow_definition_id: 'custom_flow',
        origin: 'user',
        source: { name: 'Release Flow', description: 'Custom flow' },
      }),
    ).toEqual({ name: 'Release Flow', description: 'Custom flow', isBuiltin: false })
  })

  it('maps planning task types, risks, and starting points cleanly', () => {
    expect(planningTaskTypeLabel('*')).toBe('所有任务')
    expect(planningTaskTypeLabel('implementation')).toBe('功能实现')
    expect(planningTaskTypeLabel('refactor')).toBe('重构')
    expect(planningTaskTypeLabel('research')).toBe('调研')
    expect(planningTaskTypeLabel('explanation')).toBe('解释')
    expect(planningTaskTypeLabel('diagnosis')).toBe('诊断')
    expect(planningTaskTypeLabel('general')).toBe('通用')
    expect(plannerRiskLabel('low')).toBe('低')
    expect(plannerStartingPointLabel('explore_implement_verify')).toBe('探索、实现与验证')
  })
})
