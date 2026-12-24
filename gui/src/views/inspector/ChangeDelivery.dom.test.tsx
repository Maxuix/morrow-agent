// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ApiClient } from '../../api/client'
import type { WorkspaceChange } from '../../api/changes'
import { ChangeDelivery } from './ChangeDelivery'

const before = {kind: 'file', sha256: 'a'.repeat(64), byte_size: 6, mode: 420, reason: null}
const evidence = {items: [{tool_execution_id: 'tex_one', task_run_id: 'task_one', state: 'closed', disposition: 'succeeded', started_at: '2026-11-06T10:00:00Z', ended_at: '2026-11-06T10:00:01Z', preview: ['命令：pytest'], output_artifact_ids: ['art_output'], version_status: 'later_workspace_change', coverage_message: '只观察声明文件；范围外未观察，变化来源不确定，不支持命令撤销', commands: [{command_class: 'python', status: 'exited', cwd: '.', exit_code: 0, duration_ms: 20, validation: {kind: 'pytest', scope: '.', status: 'passed', historical: false}, observation: {started_at: 'start', finished_at: 'end', files: [{path: 'src/very-long-name.ts', before, after: {...before, sha256: 'b'.repeat(64)}}, {path: 'large.bin', before, after: {kind: 'unknown', sha256: null, byte_size: null, mode: null, reason: 'file_budget'}}]}}]}], total: 2, next_cursor: 'next'}
const rows = [{change_id: 'chg_one', row_version: 3, review_state: 'reviewed'}] as WorkspaceChange[]
const props = {workspaceId: 'ws_one', sessionId: 'ses_one', params: {task_run_id: 'task_one'}, rows, viewDigest: 'v1'}
const patch = {patch: '--- a/a\n+++ b/a\n@@ -1 +1 @@\n-before\n+after\n', patch_digest: 'a'.repeat(64), historical: true, complete: true, message: '已审阅历史 A → B；未包含当前 Git 差异。', versions: [{change_id: 'chg_one', row_version: 3}]}
function api() {
  return {changeCommands: vi.fn().mockResolvedValue(evidence), changeGit: vi.fn().mockResolvedValue({status: {repository: true, staged_count: 1, unstaged_count: 2, untracked_count: 1, conflict_count: 0, truncated: false}, diff: {staged: true, diff: '+<script>inert</script>', truncated: true}}), exportReviewedPatch: vi.fn().mockResolvedValue(patch), taskArtifactContent: vi.fn().mockResolvedValue({content: 'test output', truncated: true})}
}
afterEach(() => {cleanup(); vi.restoreAllMocks()})
function expandDelivery() {
  fireEvent.click(screen.getByText('命令记录与整个工作区 Git / 导出'))
}

it('collapses commands, workspace git, and patch export behind a scoped summary by default', () => {
  const client = api()
  render(<ChangeDelivery {...props} client={client as unknown as ApiClient}/>)
  expect(screen.getByText('命令记录与整个工作区 Git / 导出')).toBeTruthy()
  expect(screen.queryByRole('button', {name: '查看命令与测试证据'})).toBeNull()
  expect(screen.queryByRole('button', {name: 'Git 暂存差异'})).toBeNull()
  expect(screen.queryByRole('button', {name: '导出所选已审阅补丁'})).toBeNull()
  expandDelivery()
  expect(screen.getByRole('button', {name: '查看命令与测试证据'})).toBeTruthy()
})

it('shows unavailable export reason when changes exist but none are selected', () => {
  const client = api()
  render(<ChangeDelivery {...props} rows={[]} hasChanges client={client as unknown as ApiClient}/>)
  expandDelivery()
  const exportBtn = screen.getByRole<HTMLButtonElement>('button', {name: '导出所选已审阅补丁'})
  expect(exportBtn.disabled).toBe(true)
  expect(screen.getByText(/需先在文件清单或「更多操作」中选择已审阅记录/)).toBeTruthy()
})

it('shows scope omissions, validation age and scoped output without offering command undo', async () => {
  const client = api()
  render(<ChangeDelivery {...props} client={client as unknown as ApiClient}/>)
  expandDelivery()
  fireEvent.click(screen.getByRole('button', {name: '查看命令与测试证据'}))
  await screen.findByText('观察到变化')
  expect(screen.getByText('变化未知')).toBeTruthy()
  expect(screen.getByText(/超过单文件/)).toBeTruthy()
  expect(screen.getByText(/该结果早于后续工作区修改/)).toBeTruthy()
  expect(screen.getByText(/验证记录：pytest/)).toBeTruthy()
  expect(screen.queryByRole('button', {name: /撤销/})).toBeNull()
  fireEvent.click(screen.getByRole('button', {name: '查看命令输出'}))
  await screen.findByText(/test output/)
  expect(client.taskArtifactContent).toHaveBeenCalledWith('ws_one', 'ses_one', 'art_output', props.params)
  client.changeCommands.mockResolvedValueOnce({items: [], total: 2, next_cursor: null})
  fireEvent.click(screen.getByRole('button', {name: '加载更多命令证据'}))
  await waitFor(() => expect(client.changeCommands).toHaveBeenLastCalledWith('ws_one', 'ses_one', {...props.params, cursor: 'next'}))
})
it('keeps staged Git separate, inert and visibly incomplete; restore invalidates the view', async () => {
  const client = api()
  render(<ChangeDelivery {...props} client={client as unknown as ApiClient}/>)
  expandDelivery()
  fireEvent.click(screen.getByRole('button', {name: 'Git 暂存差异'}))
  await screen.findByText('+<script>inert</script>')
  expect(document.querySelector('script')).toBeNull()
  expect(screen.getByText(/仅展示部分内容/)).toBeTruthy()
  expect(client.changeGit).toHaveBeenCalledWith('ws_one', 'ses_one', {...props.params, staged: '1'})
  act(() => window.dispatchEvent(new Event('morrow:workspace-restored')))
  expect(screen.queryByLabelText('Git 只读差异')).toBeNull()
})
it('exports the selected reviewed versions, then downloads only those bytes', async () => {
  const client = api()
  const create = vi.fn().mockReturnValue('blob:patch')
  vi.stubGlobal('URL', Object.assign(URL, {createObjectURL: create, revokeObjectURL: vi.fn()}))
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  const view = render(<ChangeDelivery {...props} client={client as unknown as ApiClient}/>)
  expandDelivery()
  fireEvent.click(screen.getByRole('button', {name: '导出所选已审阅补丁'}))
  fireEvent.click(await screen.findByRole('button', {name: '下载完整历史补丁'}))
  expect(client.exportReviewedPatch).toHaveBeenCalledWith('ws_one', 'ses_one', {...props.params, change_ids: ['chg_one'], versions: {chg_one: 3}})
  expect(create.mock.calls[0][0]).toBeInstanceOf(Blob)
  view.rerender(<ChangeDelivery {...props} rows={[{...rows[0], review_state: 'unreviewed'}]} client={client as unknown as ApiClient}/>)
  expect(screen.getByRole<HTMLButtonElement>('button', {name: '导出所选已审阅补丁'}).disabled).toBe(true)
})
it('does not display an old export response after the selected version changes', async () => {
  const client = api()
  let resolve!: (value: unknown) => void
  client.exportReviewedPatch.mockImplementationOnce(() => new Promise(r => {resolve = r}))
  const view = render(<ChangeDelivery {...props} client={client as unknown as ApiClient}/>)
  expandDelivery()
  fireEvent.click(screen.getByRole('button', {name: '导出所选已审阅补丁'}))
  view.rerender(<ChangeDelivery {...props} rows={[{...rows[0], row_version: 4}]} client={client as unknown as ApiClient}/>)
  await act(async () => resolve(patch))
  expect(screen.queryByRole('button', {name: '下载完整历史补丁'})).toBeNull()
})

it('keeps version evidence for an empty net patch without a download action', async () => {
  const client = api()
  client.exportReviewedPatch.mockResolvedValue({...patch, patch: ''})
  render(<ChangeDelivery {...props} client={client as unknown as ApiClient}/>)
  expandDelivery()
  fireEvent.click(screen.getByRole('button', {name: '导出所选已审阅补丁'}))
  await screen.findByText('所选记录无净变化。')
  expect(screen.getByText(/chg_one v3/)).toBeTruthy()
  expect(screen.queryByRole('button', {name: '下载完整历史补丁'})).toBeNull()
})
