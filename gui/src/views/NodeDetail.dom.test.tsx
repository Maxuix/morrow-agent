// @vitest-environment jsdom
import { it, expect, vi, afterEach } from 'vitest'
import { screen, render, fireEvent, cleanup, act } from '@testing-library/react'
import type { ApiClient } from '../api/client'
import type { NodeViewWire } from '../api/types'
import { NodeDetail } from './NodeDetail'

afterEach(cleanup)

it.each(['loaded', 'late', 'failed'])('isolates same-slot previews on node switch (%s)', async mode => {
  let resolve!: (value: {content: string; truncated: boolean}) => void
  let reject!: (err: Error) => void
  const first = new Promise<{content: string; truncated: boolean}>((yes, no) => {resolve = yes; reject = no})
  const workflowOutput = vi.fn(async (_run: string, id: string) =>
    id === 'art_alpha' ? first : {content: 'Beta content', truncated: false})
  const client = {workspaceId: 'ws_one', workflowOutput} as unknown as ApiClient
  const page = (n: string) => {
    const view = {
      node: {node_id: n, workflow_run_id: 'wrun_demo', node_run_id: 'nrun_' + n,
        agent_run_id: null, status: 'completed', started_at: null, completed_at: null},
      output_bindings: [{name: 'result', artifact_id: 'art_' + n}],
      artifacts: [], agent_generation_request_count: 1,
    } as unknown as NodeViewWire
    return <NodeDetail nodeView={view} revisionNode={null} client={client}/>
  }
  const mounted = render(page('alpha'))
  fireEvent.click(screen.getByText(/查看输出/))
  const finish = () => mode === 'failed' ? reject(new Error('Alpha error')) : resolve({content: 'Alpha content', truncated: false})
  if (mode === 'loaded') {
    await act(async () => finish())
    await screen.findByText('Alpha content')
  }
  mounted.rerender(page('beta'))
  fireEvent.click(screen.getByText(/查看输出/))
  await screen.findByText('Beta content')
  if (mode !== 'loaded') await act(async () => finish())
  const detail = screen.getByLabelText('节点 beta 详情')
  expect(detail.textContent).toContain('Beta content')
  expect(detail.textContent).not.toContain('Alpha')
  expect(workflowOutput).toHaveBeenLastCalledWith('wrun_demo', 'art_beta')
})

it('marks unresolved settlement without reporting zero usage', async () => {
  const client = {
    getAgentRun: async () => ({ terminal_metrics: null, settlement_incomplete: true }),
  } as unknown as ApiClient
  const view = {
    node: { node_id: 'alpha', agent_run_id: 'arun_demo', status: 'completed' },
    output_bindings: [], artifacts: [], agent_generation_request_count: 1,
  } as unknown as NodeViewWire
  render(<NodeDetail nodeView={view} revisionNode={null} client={client} />)
  await screen.findByText(/请求结算不完整，用量和成本未知/)
})
