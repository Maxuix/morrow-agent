// @vitest-environment jsdom
import { afterEach, it, expect, vi } from 'vitest'
import { screen, render, fireEvent, cleanup, waitFor } from '@testing-library/react'
import type { ApiClient } from '../api/client'
import { AgentPresetsPanel } from './AgentPresetsPanel'

afterEach(cleanup)

it('preserves the stored tool policy and effort, and validates prompt bytes before saving', async () => {
  const row = {
    definition_id: 'helper', origin: 'user', source_revision: 1,
    source: {
      name: 'Helper', description: 'old', role_prompt: 'inspect', access_mode_ceiling: 'read',
      tool_requirements: [{name: 'read', requirement: 'optional'}, {name: 'bash', requirement: 'forbidden'}],
      model_selection: 'invoking_active', generation_selection: {mode: 'model_default'},
    },
    head: {row_version: 1, enabled: true}, published_version: {},
  }
  const quickSaveAgent = vi.fn(async (_body: unknown) => ({definition_id: 'helper'}))
  const client = {
    agentPresets: async () => ({presets: [], revision: 0}),
    listAgentDefinitions: async () => [row],
    editorCatalogs: async () => ({providers: [], tools: []}),
    quickSaveAgent,
  }
  render(<AgentPresetsPanel client={client as unknown as ApiClient} workspace="ws_a" connection="live"/>)
  fireEvent.click(await screen.findByText('编辑基础配置'))
  expect((screen.getByLabelText('自定义 Agent 思考程度') as HTMLSelectElement).value).toBe('model_default')
  const save = screen.getByText('保存并启用') as HTMLButtonElement
  const prompt = screen.getByLabelText('自定义 Agent 提示词')
  for (const value of ['   ', '字'.repeat(2731)]) {
    fireEvent.change(prompt, {target: {value}})
    expect(save.disabled).toBe(true)
  }
  fireEvent.change(prompt, {target: {value: '字'.repeat(2730) + 'ab'}})
  expect(save.disabled).toBe(false)
  fireEvent.change(prompt, {target: {value: 'inspect'}})
  fireEvent.change(screen.getByLabelText('自定义 Agent 用途'), {target: {value: 'new'}})
  fireEvent.click(save)
  await waitFor(() => expect(quickSaveAgent).toHaveBeenCalledTimes(1))
  const sent = quickSaveAgent.mock.calls[0]![0]
  expect(sent).toMatchObject({base_definition_id: 'helper', purpose: 'new', expected_head_revision: 1})
  for (const field of ['tools', 'generation', 'model']) expect(sent).not.toHaveProperty(field)
})
