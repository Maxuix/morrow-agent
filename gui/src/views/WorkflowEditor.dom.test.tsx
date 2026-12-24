// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useState } from 'react'
import type { WorkflowDefinitionSourceWire, WorkflowStatus } from '../api/types'
import { WorkflowEditor } from './WorkflowEditor'
import { fixtureAgent, fixtureSource, THREE_STEP_SOURCE, WORKFLOW_EDITOR_FIXTURE } from '../test/fixtures/workflowEditor'

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

globalThis.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver
if (!HTMLDialogElement.prototype.showModal) {
  HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', '') }
  HTMLDialogElement.prototype.close = function () { this.removeAttribute('open') }
}

afterEach(cleanup)

function renderEditor(source: WorkflowDefinitionSourceWire = THREE_STEP_SOURCE, onChange = vi.fn()) {
  render(
    <WorkflowEditor
      source={source}
      diagnostics={[]}
      agents={[...WORKFLOW_EDITOR_FIXTURE.agents]}
      contracts={[...WORKFLOW_EDITOR_FIXTURE.contracts]}
      disabled={false}
      onChange={onChange}
      scope={{ workspaceId: 'ws_dom', draftId: source.workflow_definition_id }}
    />,
  )
  return onChange
}

function renderControlled(statuses: Record<string, WorkflowStatus> = {}) {
  const changes = vi.fn<(source: WorkflowDefinitionSourceWire) => void>()
  function Controlled() {
    const [source, setSource] = useState(THREE_STEP_SOURCE)
    return <WorkflowEditor source={source} diagnostics={[]} agents={[...WORKFLOW_EDITOR_FIXTURE.agents]}
      contracts={[]} disabled={false} nodeStatuses={statuses} onChange={next => {
        setSource(next)
        changes(next)
      }} />
  }
  render(<Controlled />)
  return changes
}

describe('WorkflowEditor semantic DOM', () => {
  it('renders the canvas-first layout and preserves hidden Source fields while editing', () => {
    const onChange = renderEditor()
    expect(screen.getByRole('region', { name: '流程画布' })).toBeTruthy()
    expect(screen.getByTestId('rf__node-research').querySelector('.workflow-node-card')).toBeTruthy()
    expect(screen.getByLabelText('工作流名称')).toBeTruthy()
    expect(screen.getByLabelText('任务目标')).toBeTruthy()

    const original = THREE_STEP_SOURCE.nodes[0]!
    fireEvent.change(screen.getByLabelText('任务目标'), { target: { value: '新的首行目标\n完整上下文仍由用户编辑' } })
    const next = onChange.mock.lastCall?.[0] as WorkflowDefinitionSourceWire
    expect(next.nodes[0]?.task_contract.objective).toBe('新的首行目标\n完整上下文仍由用户编辑')
    expect(next.nodes[0]?.task_contract.scope).toEqual(original.task_contract.scope)
    expect(next.nodes[0]?.task_contract.source_refs).toEqual(original.task_contract.source_refs)
    expect(next.nodes[0]?.input_bindings).toEqual(original.input_bindings)
    expect(next.nodes[0]?.output_contracts).toEqual(original.output_contracts)
  })

  it('preserves spaces, blank lines and Chinese composition in list fields', () => {
    const changes = renderControlled()
    for (const label of ['任务范围', '显式限制']) {
      const input = screen.getByLabelText<HTMLTextAreaElement>(label)
      input.focus()
      fireEvent.change(input, { target: { value: 'first ' } })
      expect(input.value).toBe('first ')
      fireEvent.change(input, { target: { value: 'first \n\n' } })
      fireEvent.compositionStart(input)
      fireEvent.change(input, { target: { value: 'first \n\nzhong' } })
      fireEvent.change(input, { target: { value: 'first \n\n中文 ' } })
      fireEvent.compositionEnd(input, { data: '中文 ' })
      expect(input.value).toBe('first \n\n中文 ')
      expect(document.activeElement).toBe(input)
      const task = changes.mock.lastCall?.[0].nodes[0]?.task_contract
      expect(label === '任务范围' ? task?.scope : task?.constraints).toEqual(['first ', '', '中文 '])
    }
  })

  it('keeps the output and connection input rows mounted through a rename', () => {
    const changes = renderControlled()
    const output = screen.getByLabelText<HTMLInputElement>('结果名称 result')
    output.focus()
    fireEvent.change(output, { target: { value: '' } })
    expect(output.value).toBe('')
    expect(changes).not.toHaveBeenCalled()
    fireEvent.change(output, { target: { value: 'renamed' } })
    expect(screen.getByLabelText('结果名称 renamed')).toBe(output)
    expect(document.activeElement).toBe(output)
    fireEvent.click(screen.getByRole('button', { name: '编辑连接 research → implement' }))
    const input = screen.getByLabelText<HTMLInputElement>('目标输入名称 1')
    input.focus()
    fireEvent.change(input, { target: { value: '' } })
    expect(input.value).toBe('')
    fireEvent.change(input, { target: { value: 'materials' } })
    expect(document.activeElement).toBe(input)
    expect(screen.getByLabelText('目标输入名称 1')).toBe(input)
    fireEvent.click(screen.getByRole('button', { name: '确认连接修改' }))
    expect(changes.mock.lastCall?.[0].nodes[1]?.input_bindings[0]?.input_name).toBe('materials')
  })

  it('allows connections and deletion on the Future side of a Past node', () => {
    const changes = renderControlled({ research: 'completed' })
    fireEvent.click(screen.getByRole('button', { name: '编辑连接 research → implement' }))
    expect(screen.getByRole('region', { name: '连接详情' }).textContent).not.toContain('只读')
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    fireEvent.click(within(screen.getByTestId('rf__node-implement')).getByRole('button', { hidden: true }))
    fireEvent.click(screen.getByRole('button', { name: '删除步骤' }))
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }))
    expect(changes.mock.lastCall?.[0].nodes.map(node => node.node_id)).toEqual(['research', 'review'])
    expect(changes.mock.lastCall?.[0].edges).toEqual([])
  })

  it('keeps invalid numeric input local and exposes the advanced settings semantics', () => {
    const onChange = renderEditor()
    expect(screen.getAllByText('使用默认设置').length).toBeGreaterThan(0)
    fireEvent.change(screen.getByLabelText('整个流程的模型调用次数上限'), { target: { value: '0' } })
    expect(screen.getByRole('alert').textContent).toContain('大于 0')
    expect(onChange).not.toHaveBeenCalled()
    expect(screen.queryByText('启动后允许继续发起执行的窗口，不是单条请求超时或强制取消。')).toBeNull()
    fireEvent.focus(screen.getByLabelText('准入时限（秒）'))
    expect(screen.getByText('启动后允许继续发起执行的窗口，不是单条请求超时或强制取消。')).toBeTruthy()
  })

  it('requires an explicit context conversion before adding a second step', () => {
    const first = structuredClone(THREE_STEP_SOURCE.nodes[0]!)
    first.conversation_scope = 'invoking_session'
    const source = fixtureSource('single_invoking', '单节点', [first], [], [{ node_id: first.node_id, output_slot: 'result' }])
    const onChange = renderEditor(source)
    fireEvent.change(screen.getByLabelText('添加步骤助手'), { target: { value: fixtureAgent('writer', '实现助手', { accessMode: 'write' }).definition_id } })
    fireEvent.click(screen.getByRole('button', { name: '添加步骤' }))
    expect(screen.getByText('需要转换会话范围')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(onChange).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '添加步骤' }))
    fireEvent.click(screen.getByRole('button', { name: '转为独立对话并添加' }))
    expect(onChange).toHaveBeenCalledTimes(1)
    const next = onChange.mock.calls[0]?.[0] as WorkflowDefinitionSourceWire
    expect(next.nodes).toHaveLength(2)
    expect(next.nodes[0]?.conversation_scope).toBe('isolated')
    expect(next.nodes[1]?.access_mode).toBe('write')
    expect(next.edges).toEqual([])
  })

  it('keeps every required delivery output visible and edits one item without collapsing the list', () => {
    const source = structuredClone(WORKFLOW_EDITOR_FIXTURE.sources.multiOutput)
    source.nodes[0]?.output_contracts.push({ kind: 'TextResult', version: 1, slot: 'archive', required_for_node_completion: true })
    const onChange = renderEditor(source)
    expect(screen.getByLabelText('最终输出 1')).toBeTruthy()
    expect(screen.getByLabelText('最终输出 2')).toBeTruthy()
    expect(screen.getAllByText('produce.summary').length).toBeGreaterThan(0)
    expect(screen.getAllByText('produce.evidence').length).toBeGreaterThan(0)
    fireEvent.change(screen.getByLabelText('最终输出 2'), { target: { value: 'produce.archive' } })
    const next = onChange.mock.lastCall?.[0] as WorkflowDefinitionSourceWire
    expect(next.required_outputs).toEqual([
      { node_id: 'produce', output_slot: 'summary' },
      { node_id: 'produce', output_slot: 'archive' },
    ])
  })

  it('previews edge deletion and commits control plus selected data cleanup once', () => {
    const onChange = renderEditor()
    fireEvent.click(screen.getByRole('button', { name: '删除连接 research → implement' }))
    expect(screen.getByText('确认删除控制依赖')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(onChange).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: '删除连接 research → implement' }))
    fireEvent.click(screen.getByLabelText('同时移除这些数据传递'))
    fireEvent.click(screen.getByRole('button', { name: '确认删除依赖' }))
    expect(onChange).toHaveBeenCalledTimes(1)
    const next = onChange.mock.lastCall?.[0] as WorkflowDefinitionSourceWire
    expect(next.edges).toEqual([{ from_node_id: 'implement', to_node_id: 'review' }])
    expect(next.nodes.find(node => node.node_id === 'implement')?.input_bindings).toEqual([])
  })

  it('shows node deletion impact before removing a non-final step', () => {
    const onChange = renderEditor()
    const trigger = screen.getByRole('button', { name: '删除步骤' })
    trigger.focus()
    fireEvent.click(trigger)
    expect(screen.getByText('确认删除步骤')).toBeTruthy()
    expect(screen.getByText('受影响的控制依赖：research->implement')).toBeTruthy()
    expect(onChange).not.toHaveBeenCalled()
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '取消' }))
    fireEvent(screen.getByRole('dialog', { name: '确认删除步骤' }), new Event('cancel', {cancelable: true}))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(document.activeElement).toBe(trigger)
    expect(onChange).not.toHaveBeenCalled()
  })

  it('requires a replacement before deleting the only selected final output', () => {
    const source = fixtureSource(
      'delete_output',
      '删除结果',
      [THREE_STEP_SOURCE.nodes[0]!, THREE_STEP_SOURCE.nodes[1]!],
      [{ from_node_id: 'research', to_node_id: 'implement' }],
      [{ node_id: 'research', output_slot: 'result' }],
    )
    const onChange = renderEditor(source)
    fireEvent.click(screen.getByRole('button', { name: '删除步骤' }))
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }))
    expect(screen.getByRole('alert').textContent).toContain('选择不同的替代结果')
    expect(onChange).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('替代结果 research.result'), { target: { value: 'implement.result' } })
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }))
    expect(onChange).toHaveBeenCalledTimes(1)
    const next = onChange.mock.lastCall?.[0] as WorkflowDefinitionSourceWire
    expect(next.nodes.map(node => node.node_id)).toEqual(['implement'])
    expect(next.required_outputs).toEqual([{ node_id: 'implement', output_slot: 'result' }])
  })

  it('renames exact output references and keeps consumer contract metadata for explicit repair', () => {
    const onChange = renderEditor()
    fireEvent.change(screen.getByLabelText('结果名称 result'), { target: { value: 'background' } })
    const renamed = onChange.mock.lastCall?.[0] as WorkflowDefinitionSourceWire
    expect(renamed.nodes[0]?.output_contracts[0]?.slot).toBe('background')
    expect(renamed.nodes[1]?.input_bindings[0]).toMatchObject({
      accepts: { kind: 'TextResult', version: 1 },
      node_output: { node_id: 'research', output_slot: 'background' },
    })

    cleanup()
    const typedChange = vi.fn()
    renderEditor(THREE_STEP_SOURCE, typedChange)
    fireEvent.change(screen.getByLabelText('结果类型 result'), { target: { value: 'ImplementationPatch' } })
    const typed = typedChange.mock.lastCall?.[0] as WorkflowDefinitionSourceWire
    expect(typed.nodes[0]?.output_contracts[0]?.kind).toBe('ImplementationPatch')
    expect(typed.nodes[1]?.input_bindings[0]).toMatchObject({ accepts: { kind: 'TextResult', version: 1 } })
  })

  it('lists steps before inspector on narrow screens, preserves selection on return, and keeps a single arrange button', () => {
    vi.stubGlobal('matchMedia', vi.fn(() => ({
      matches: true,
      media: '(max-width: 900px)',
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })))
    try {
      renderEditor()
      expect(screen.getAllByRole('button', { name: '整理布局' })).toHaveLength(1)
      const stepList = screen.getByRole('region', { name: '步骤列表' })
      expect(stepList).toBeTruthy()
      const panels = document.querySelector('.workflow-editor-panels')!
      expect(panels.classList.contains('is-inspector-open')).toBe(false)

      // Enter details from step list, then return while keeping selected node marked.
      fireEvent.click(within(stepList).getByRole('button', { name: /根据背景信息完成实现工作/ }))
      expect(panels.classList.contains('is-inspector-open')).toBe(true)
      const backBtn = screen.getByRole('button', { name: /返回步骤列表/ })
      fireEvent.click(backBtn)
      expect(panels.classList.contains('is-inspector-open')).toBe(false)
      expect(within(stepList).getByRole('button', { name: /根据背景信息完成实现工作（当前选中）/ }).getAttribute('aria-current')).toBe('step')
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
