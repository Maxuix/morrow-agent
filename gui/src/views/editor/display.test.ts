import { describe, expect, it } from 'vitest'
import {
  buildReadOnlyTemplateSteps,
  buildStepDisplayModels,
  objectiveTitle,
  summarizeWorkflowTemplate,
  truncateDisplay,
} from './display'
import { fixtureAgent, fixtureSource, THREE_STEP_SOURCE } from '../../test/fixtures/workflowEditor'

describe('workflow step display model', () => {
  it('uses the first semantic objective line and keeps the full title separately', () => {
    expect(objectiveTitle('  \n  先收集资料   \n再写报告')).toBe('先收集资料')
    const source = fixtureSource('display', 'Display', [
      {
        ...THREE_STEP_SOURCE.nodes[0]!,
        node_id: 'one',
        task_contract: { objective: '  第一行目标\n第二行不能成为标题', scope: [], constraints: [], source_refs: [] },
      },
    ], [], [{ node_id: 'one', output_slot: 'result' }])
    const model = buildStepDisplayModels(source, [fixtureAgent('helper', '真实助手')])[0]!
    expect(model.title).toBe('第一行目标')
    expect(model.fullTitle).toBe('第一行目标 第二行不能成为标题')
    expect(model.agentName).toBe('未命名助手')
    expect(model.nodeId).toBe('one')
  })

  it('uses node identifiers to distinguish duplicate titles without implying order', () => {
    const source = fixtureSource('duplicates', 'Duplicates', [
      {
        ...THREE_STEP_SOURCE.nodes[0]!,
        node_id: 'a',
        task_contract: { objective: '相同目标', scope: [], constraints: [], source_refs: [] },
      },
      {
        ...THREE_STEP_SOURCE.nodes[0]!,
        node_id: 'b',
        task_contract: { objective: '相同目标', scope: [], constraints: [], source_refs: [] },
      },
    ], [], [{ node_id: 'a', output_slot: 'result' }])
    const models = buildStepDisplayModels(source, [])
    expect(models.map(model => model.cardTitle)).toEqual(['相同目标 · a', '相同目标 · b'])
    expect(models.map(model => model.nodeId)).toEqual(['a', 'b'])
  })

  it('truncates by code point and falls back for an empty objective', () => {
    expect(truncateDisplay('😀'.repeat(5), 5)).toBe('😀😀😀😀…')
    expect(objectiveTitle(' \n\t')).toBe('未命名步骤')
  })

  it('summarizes template purpose, step count, rw capability, and missing prerequisites', () => {
    const summary = summarizeWorkflowTemplate(
      {
        workflow_definition_id: 'builtin_explore_implement_verify',
        origin: 'builtin',
        source_revision: 1,
        revoked: false,
        desired_ahead_of_published: false,
        source: THREE_STEP_SOURCE,
        head: { workflow_revision_id: 'wrev_1', row_version: 1, enabled: true },
        published_revision: null,
      },
      [fixtureAgent('researcher', '研究助手')],
      true,
    )
    expect(summary.isBuiltin).toBe(true)
    expect(summary.isReadOnly).toBe(true)
    expect(summary.stepCount).toBe(3)
    expect(summary.capabilityLabel).toBe('可写入（1/3 步）')
    expect(summary.missingConditions).toEqual(['缺少助手：writer、reviewer'])
  })

  it('aggregates multiple unpublished agents under one concise reason without repeating the prefix', () => {
    const summary = summarizeWorkflowTemplate(
      {
        workflow_definition_id: 'builtin_explore_implement_verify',
        origin: 'builtin',
        source_revision: 1,
        revoked: false,
        desired_ahead_of_published: false,
        source: THREE_STEP_SOURCE,
        head: { workflow_revision_id: 'wrev_1', row_version: 1, enabled: true },
        published_revision: null,
      },
      [
        fixtureAgent('researcher', '探索助手', { published: false }),
        fixtureAgent('writer', '实现助手', { published: false }),
        fixtureAgent('reviewer', '验证助手', { published: false }),
      ],
      true,
    )
    expect(summary.missingConditions).toEqual([
      '助手未发布可用版本：探索助手、实现助手、验证助手',
    ])
  })

  it('orders read-only template steps by dependency without mutating source or mis-mapping permissions', () => {
    const [research, implement, review] = THREE_STEP_SOURCE.nodes
    const idOrderedSource = fixtureSource(
      'builtin_explore_implement_verify',
      'Explore Implement Verify',
      [
        { ...implement!, node_id: 'implement', access_mode: 'write' },
        { ...research!, node_id: 'explore', access_mode: 'read' },
        { ...review!, node_id: 'verify', access_mode: 'read' },
      ],
      [
        { from_node_id: 'explore', to_node_id: 'implement' },
        { from_node_id: 'implement', to_node_id: 'verify' },
      ],
      [{ node_id: 'verify', output_slot: 'result' }],
    )

    const ordered = buildReadOnlyTemplateSteps(idOrderedSource, [
      fixtureAgent('researcher', '研究助手'),
      fixtureAgent('writer', '实现助手', { accessMode: 'write' }),
      fixtureAgent('reviewer', '检查助手'),
    ])

    expect(ordered.map(item => item.step.nodeId)).toEqual(['explore', 'implement', 'verify'])
    expect(ordered.map(item => item.accessMode)).toEqual(['read', 'write', 'read'])
    expect(ordered.map(item => item.layer)).toEqual([0, 1, 2])
    expect(ordered.map(item => item.predecessors.map(pred => pred.nodeId))).toEqual([
      [],
      ['explore'],
      ['implement'],
    ])
    // Original source and editor display models keep raw order untouched.
    expect(idOrderedSource.nodes.map(node => node.node_id)).toEqual(['implement', 'explore', 'verify'])
    expect(buildStepDisplayModels(idOrderedSource, []).map(model => model.nodeId)).toEqual([
      'implement',
      'explore',
      'verify',
    ])
  })

  it('preserves all nodes and peer stages on parallel branches, cycles, and missing edge endpoints', () => {
    const [research, implement, review] = THREE_STEP_SOURCE.nodes
    const parallel = fixtureSource(
      'parallel',
      'Parallel',
      [
        { ...review!, node_id: 'merge', access_mode: 'write' },
        { ...research!, node_id: 'right', access_mode: 'read' },
        { ...research!, node_id: 'left', access_mode: 'read' },
        { ...research!, node_id: 'start', access_mode: 'read' },
      ],
      [
        { from_node_id: 'start', to_node_id: 'left' },
        { from_node_id: 'start', to_node_id: 'right' },
        { from_node_id: 'left', to_node_id: 'merge' },
        { from_node_id: 'right', to_node_id: 'merge' },
      ],
      [{ node_id: 'merge', output_slot: 'result' }],
    )
    const parallelSteps = buildReadOnlyTemplateSteps(parallel, [])
    expect(parallelSteps.map(item => item.step.nodeId)).toEqual(['start', 'left', 'right', 'merge'])
    expect(parallelSteps.map(item => item.layer)).toEqual([0, 1, 1, 2])
    expect(parallelSteps[1]!.parallelCount).toBe(2)
    expect(parallelSteps[2]!.parallelCount).toBe(2)
    expect(parallelSteps[3]!.accessMode).toBe('write')

    const broken = fixtureSource(
      'broken',
      'Broken',
      [
        { ...implement!, node_id: 'b', access_mode: 'write' },
        { ...research!, node_id: 'a', access_mode: 'read' },
        { ...review!, node_id: 'c', access_mode: 'read' },
      ],
      [
        { from_node_id: 'a', to_node_id: 'b' },
        { from_node_id: 'b', to_node_id: 'a' },
        { from_node_id: 'missing_node', to_node_id: 'c' },
        { from_node_id: 'c', to_node_id: 'missing_target' },
      ],
      [{ node_id: 'c', output_slot: 'result' }],
    )
    const brokenSteps = buildReadOnlyTemplateSteps(broken, [])
    expect(brokenSteps).toHaveLength(3)
    expect(brokenSteps.map(item => item.step.nodeId).sort()).toEqual(['a', 'b', 'c'])
    expect(brokenSteps.every(item => item.hasCycle)).toBe(true)
    const stepC = brokenSteps.find(item => item.step.nodeId === 'c')!
    expect(stepC.predecessors).toEqual([{ nodeId: 'missing_node', title: 'missing_node', missing: true }])
    expect(brokenSteps.find(item => item.step.nodeId === 'b')!.accessMode).toBe('write')
    expect(brokenSteps.find(item => item.step.nodeId === 'a')!.accessMode).toBe('read')
  })
})
