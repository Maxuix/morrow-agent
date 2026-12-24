// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor, cleanup } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ApiClient } from '../../api/client'
import type { WorkspaceChange, RestoreOperation } from '../../api/changes'
import type { InspectorStore } from '../../state/inspector'
import { ChangesInspector } from './ChangesInspector'
import { EvidenceSourceBar } from './EvidenceSourceBar'

const manifest = {exists: true, sha256: 'a'.repeat(64), byte_size: 4, mode: 420, snapshot_id: 'art_before'}
const row: WorkspaceChange = {change_id: 'chg_one', task_run_id: 'task_one', tool_execution_id: 'tex_one', workspace_sequence: 1, path: 'src/a-very-long-name.ts', operation: 'replace', origin: 'tool', related_change_ids: [], before: manifest, after: {...manifest, sha256: 'b'.repeat(64)}, effect_state: 'applied', coverage: 'complete', omission_reason: null, review_state: 'unreviewed', row_version: 2, restore_support: 'ready', restore_reason: null}
const operation: RestoreOperation = {operation_id: 'rst_one', session_id: 'ses_one', preview_digest: 'c'.repeat(64), state: 'previewed', items: [{change_ids: ['chg_one'], change_id: null, path: row.path, expected: row.after, desired: row.before, capture_name: '.morrow-restore-capture', temporary_name: '.morrow-restore-new', state: 'pending', reason: null}], expires_at: '2099-01-01T00:00:00Z', apply_command_id: null}
const page = {items: [row], next_cursor: null, view_digest: 'd', uncovered_commands: 1, coverage_message: '仅受控文本写入可撤销', empty_message: null}
function client() {
  return {
    workspaceChanges: vi.fn().mockResolvedValue(page),
    workspaceChangeDiff: vi.fn().mockResolvedValue({change: row, before: row.before, after: row.after, diff: '--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+<script>inert</script>', next_offset: null, complete: true, restore_support: 'ready'}),
    previewRestore: vi.fn().mockResolvedValue(operation),
    applyRestore: vi.fn().mockResolvedValue({...operation, state: 'completed', items: [{...operation.items[0], state: 'applied', change_id: 'chg_restore'}]}),
    reviewChanges: vi.fn().mockResolvedValue({reviewed: ['chg_one']}),
    restoreStatus: vi.fn().mockResolvedValue({...operation, state: 'completed'}),
  }
}
const props = {active: true, workspaceId: 'ws_one', sessionId: 'ses_one', currentTaskRunId: 'task_one'}
afterEach(() => {cleanup(); sessionStorage.clear()})

it('drops selections outside a refreshed first page and sends complete review versions', async () => {
  const api = client()
  const second = {...row, change_id: 'chg_second', workspace_sequence: 2, path: 'src/second.ts', row_version: 7}
  api.workspaceChanges.mockResolvedValueOnce({...page, next_cursor: 'next'})
    .mockResolvedValueOnce({...page, items: [second]})
    .mockResolvedValue(page)
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  fireEvent.click(await screen.findByRole('button', {name: /加载更多/}))
  fireEvent.click(await screen.findByRole('checkbox', {name: /选择 src\/second/}))
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  await waitFor(() => expect(screen.queryByRole('checkbox', {name: /选择 src\/second/})).toBeNull())
  expect(screen.queryByRole('region', {name: '批量操作栏'})).toBeNull()
  expect(api.reviewChanges).not.toHaveBeenCalled()
  fireEvent.click(screen.getByText('更多操作'))
  fireEvent.click(screen.getByRole('checkbox', {name: /选择 src/}))
  fireEvent.click(screen.getByRole('button', {name: '标记已审阅'}))
  await waitFor(() => expect(api.reviewChanges).toHaveBeenCalledTimes(1))
  expect(api.reviewChanges.mock.calls[0][2]).toMatchObject({change_ids: ['chg_one'], versions: {chg_one: 2}})
})

it('retains unchanged selections on refresh but drops a changed version', async () => {
  const api = client()
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  fireEvent.click(await screen.findByText('更多操作'))
  fireEvent.click(screen.getByRole('checkbox', {name: /选择 src/}))
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  expect((screen.getByRole('checkbox', {name: /选择 src/}) as HTMLInputElement).checked).toBe(true)
  api.workspaceChanges.mockResolvedValue({...page, items: [{...row, row_version: 3}]})
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  await waitFor(() => expect((screen.getByRole('checkbox', {name: /选择 src/}) as HTMLInputElement).checked).toBe(false))
  expect(screen.queryByRole('region', {name: '批量操作栏'})).toBeNull()
  fireEvent.click(screen.getByRole('button', {name: '标记已审阅'}))
  await waitFor(() => expect(api.reviewChanges).toHaveBeenCalledTimes(1))
  expect(api.reviewChanges.mock.calls[0][2]).toMatchObject({change_ids: ['chg_one'], versions: {chg_one: 3}})
})

it('labels deferred integrity checks separately from unavailable recovery materials', async () => {
  const api = client()
  api.workspaceChanges.mockResolvedValue({...page, items: [{...row, restore_support: 'deferred', restore_reason: '完整性检查待预览时进行'}]})
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  await screen.findByText(/待预览检查/)
  expect(screen.getByText('完整性检查待预览时进行')).toBeTruthy()
  expect(screen.queryByText(/恢复材料不可用/)).toBeNull()
})

it.each([true, false])('accepts only server-bound leaf tasks, authorized=%s', async allowed => {
  const api = client()
  api.workspaceChanges.mockResolvedValue({...page, scope: {
    task_run_id: 'task_root', task_ids: allowed ? ['task_root', row.task_run_id] : ['task_root'],
    workflow_run_ids: ['wrun_one'], node_run_ids: ['nrun_one'],
  }})
  render(<ChangesInspector {...props} target={{taskRunId:'task_root'}} client={api as unknown as ApiClient}/>)
  if (allowed) {
    const button = await screen.findByRole<HTMLButtonElement>('button',{name:'预览撤销'})
    expect(button.disabled).toBe(false)
    fireEvent.click(button)
    expect(api.previewRestore.mock.calls[0][2].task_run_id).toBe('task_root')
  } else {
    await screen.findByText(/返回的修改记录与当前固定目标不一致/)
    expect(api.workspaceChangeDiff).not.toHaveBeenCalled()
  }
})

describe('scoped changes review and undo', () => {
  it('auto-expands single readable diff without writes; review does not restore a file', async () => {
    const api = client()
    render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    await screen.findByText(/另有 1 条命令/)
    await screen.findByText('+<script>inert</script>')
    expect(screen.queryByRole('button', {name: '查看历史 Diff'})).toBeNull()
    expect(document.querySelector('script')).toBeNull()
    expect(screen.queryByRole('checkbox', {name: /选择 src/})).toBeNull()
    expect(api.reviewChanges).not.toHaveBeenCalled()
    expect(api.previewRestore).not.toHaveBeenCalled()
    expect(api.applyRestore).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', {name: '标记已审阅'}))
    await waitFor(() => expect(api.reviewChanges).toHaveBeenCalledTimes(1))
    expect(api.applyRestore).not.toHaveBeenCalled()
  })

  it('requires a preview and explicit confirmation; duplicate clicks keep one operation', async () => {
    const api = client()
    render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    await screen.findByText(row.path)
    fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
    await screen.findByRole('button', {name: '确认恢复 1 个文件'})
    expect(api.applyRestore).not.toHaveBeenCalled()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', {name: '确认恢复 1 个文件'}))
      fireEvent.click(screen.getByRole('button', {name: '确认恢复 1 个文件'}))
    })
    expect(api.applyRestore).toHaveBeenCalledTimes(1)
    expect(api.applyRestore.mock.calls[0][2].preview_digest).toBe(operation.preview_digest)
    expect(screen.getByRole('button', {name: '预览恢复刚才撤销的内容'})).toBeTruthy()
    expect(screen.getByText(/原任务结果、审阅和测试记录仍属于历史版本/)).toBeTruthy()
  })

  it('selects the whole loaded file chain in the default net view', async () => {
    const api = client()
    api.workspaceChanges.mockResolvedValue({...page, items: [row, {...row, change_id: 'chg_two', workspace_sequence: 2, before: row.after, after: {...row.after, sha256: 'e'.repeat(64)}}]})
    render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    await screen.findByText(row.path)
    fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
    await waitFor(() => expect(api.previewRestore).toHaveBeenCalledTimes(1))
    expect(api.previewRestore.mock.calls[0][2].change_ids).toEqual(['chg_one', 'chg_two'])
  })

  it('queries an uncertain operation on reconnect without resubmitting', async () => {
    const api = client()
    api.applyRestore.mockRejectedValueOnce(new Error('connection lost'))
    api.restoreStatus.mockResolvedValueOnce({...operation, state:'completed', items:[{...operation.items[0], state:'applied'}]})
    const restored = vi.fn()
    window.addEventListener('morrow:workspace-restored', restored, {once:true})
    render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    fireEvent.click(await screen.findByRole('button', {name: /预览撤销/}))
    fireEvent.click(await screen.findByRole('button', {name: '确认恢复 1 个文件'}))
    await screen.findByRole('button', {name: '查询原操作状态'})
    expect(screen.getByRole<HTMLButtonElement>('button', {name:'确认恢复 1 个文件'}).disabled).toBe(true)
    await act(async () => { window.dispatchEvent(new Event('online')) })
    expect(api.restoreStatus).toHaveBeenCalledWith('ws_one','ses_one','rst_one')
    expect(api.applyRestore).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(/恢复结果待核对/)).toBeNull()
    expect(screen.queryByText('connection lost')).toBeNull()
    expect(restored).toHaveBeenCalledWith(expect.objectContaining({
      detail: {workspaceId: 'ws_one', sessionId: 'ses_one', paths: [row.path]},
    }))
  })

  it('queries the persisted operation after a lost response and remount', async () => {
    const api = client()
    api.applyRestore.mockRejectedValueOnce(new Error('connection lost'))
    const mounted = render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    await screen.findByText(row.path)
    fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
    fireEvent.click(await screen.findByRole('button', {name: '确认恢复 1 个文件'}))
    await screen.findByText('connection lost')
    mounted.unmount()
    render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    await waitFor(() => expect(api.restoreStatus).toHaveBeenCalledWith('ws_one', 'ses_one', 'rst_one'))
    expect(api.applyRestore).toHaveBeenCalledTimes(1)
  })
})

it('previews only the selected hunk and renders C→D separately from history', async () => {
  const api = client()
  const hunks = [
    {hunk_id: 'a'.repeat(64), before_start: 1, before_count: 1, after_start: 1, after_count: 1, excerpt: 'first old → first new'},
    {hunk_id: 'b'.repeat(64), before_start: 7, before_count: 1, after_start: 7, after_count: 1, excerpt: 'second old → second new'},
  ]
  api.workspaceChangeDiff.mockResolvedValue({...await api.workspaceChangeDiff(), hunks})
  api.previewRestore.mockResolvedValue({...operation, items: [{
    ...operation.items[0], hunk_ids: [hunks[1].hunk_id], preview_diff: '-second new\n+second old',
  }]})
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  await screen.findByText('+<script>inert</script>')
  expect(screen.queryByRole('checkbox', {name: /修改块 2/})).toBeNull()
  fireEvent.click(screen.getByRole('button', {name: '按修改块撤销'}))
  fireEvent.click(await screen.findByRole('checkbox', {name: /修改块 2/}))
  fireEvent.click(screen.getByRole('button', {name: '预览撤销 1 个修改块'}))
  await screen.findByLabelText('恢复结果差异')
  expect(api.previewRestore.mock.calls[0][2]).toMatchObject({
    change_ids: [row.change_id], hunk_ids: [hunks[1].hunk_id],
  })
  expect(api.applyRestore).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', {name: '确认恢复 1 个文件'}))
  await waitFor(() => expect(api.applyRestore).toHaveBeenCalledTimes(1))
})

it('shows both move paths and disables confirmation for a stale preview', async () => {
  const api = client()
  api.workspaceChanges.mockResolvedValue({...page, items: [{
    ...row, operation: 'move', destination_path: 'other/new.ts',
  }]})
  api.previewRestore.mockResolvedValue({...operation, items: [{
    ...operation.items[0], path: 'other/new.ts', destination_path: row.path,
    structure: 'move', preview_unavailable: true,
  }]})
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  await screen.findByText(`${row.path} → other/new.ts`)
  fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
  await screen.findByText(`other/new.ts → ${row.path}`)
  const confirm = await screen.findByRole<HTMLButtonElement>('button', {name: '确认恢复 1 个文件'})
  expect(confirm.disabled).toBe(true)
})

it('defaults to unified diff in a narrow inspector and keeps an explicit mode on resize', async () => {
  let measure: ResizeObserverCallback | undefined
  const disconnect = vi.fn()
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { measure = callback }
    observe() {}
    disconnect = disconnect
  })
  try {
    const api = client()
    const view = render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    const resize = (width: number) => act(() => measure?.(
      [{contentRect: {width}} as ResizeObserverEntry],
      {} as ResizeObserver,
    ))
    resize(320)
    await screen.findByText('+<script>inert</script>')
    expect((await screen.findByRole('button', {name: '统一 Diff'})).getAttribute('aria-pressed')).toBe('true')
    resize(880)
    expect(screen.getByRole('button', {name: '两侧对照'}).getAttribute('aria-pressed')).toBe('true')
    resize(367)
    expect(screen.getByRole('button', {name: '统一 Diff'}).getAttribute('aria-pressed')).toBe('true')
    fireEvent.click(screen.getByRole('button', {name: '两侧对照'}))
    resize(340)
    expect(screen.getByRole('button', {name: '两侧对照'}).getAttribute('aria-pressed')).toBe('true')
    expect(api.workspaceChangeDiff).toHaveBeenCalledTimes(1)
    view.unmount()
    expect(disconnect).toHaveBeenCalledOnce()
  } finally {
    vi.unstubAllGlobals()
  }
})

it('invalidates an in-flight preview when the selected files change', async () => {
  const api = client()
  let finish!: (value: RestoreOperation) => void
  api.previewRestore.mockReturnValue(new Promise<RestoreOperation>(resolve => {finish = resolve}))
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  fireEvent.click(await screen.findByText('更多操作'))
  const checkbox = screen.getByRole('checkbox', {name: /选择 src/})
  fireEvent.click(checkbox)
  fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
  expect(screen.getByText('正在生成恢复预览…')).toBeTruthy()
  fireEvent.click(checkbox)
  await act(async () => finish(operation))
  expect(screen.queryByRole('button', {name: '确认恢复 1 个文件'})).toBeNull()
  expect(api.applyRestore).not.toHaveBeenCalled()
})

it('discards the unsubmitted preview across task changes and panel reopen', async () => {
  const api = client()
  const view = render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  await screen.findByText(row.path)
  fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
  await screen.findByRole('button', {name: '确认恢复 1 个文件'})
  expect(document.activeElement?.textContent).toBe(`将恢复 ${row.path} 的内容`)
  api.workspaceChanges.mockResolvedValue({...page, items: [{...row, task_run_id: 'task_two'}]})
  view.rerender(<ChangesInspector {...props} currentTaskRunId="task_two" client={api as unknown as ApiClient}/>)
  await screen.findByText('更多操作')
  view.unmount()
  api.workspaceChanges.mockResolvedValue(page)
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  await screen.findByText('更多操作')
  expect(screen.queryByRole('button', {name: '确认恢复 1 个文件'})).toBeNull()
  expect(api.restoreStatus).not.toHaveBeenCalled()
})

it('retains a reviewed selection on a later page and enables export for its new version', async () => {
  const api = client()
  const second = {...row, change_id: 'chg_second', workspace_sequence: 2, path: 'src/second.ts', row_version: 7}
  let reviewed = false
  api.workspaceChanges.mockImplementation(async (_ws, _sid, params) => params.cursor
    ? {...page, items: [reviewed ? {...second, row_version: 8, review_state: 'reviewed'} : second]}
    : {...page, next_cursor: 'more'})
  api.reviewChanges.mockImplementation(async () => {
    reviewed = true
    return {reviewed: ['chg_second'], versions: {chg_second: 8}}
  })
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  fireEvent.click(await screen.findByRole('button', {name: /加载更多/}))
  fireEvent.click(await screen.findByRole('checkbox', {name: /选择 src\/second/}))
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  expect(screen.getByRole<HTMLInputElement>('checkbox', {name: /选择 src\/second/}).checked).toBe(true)
  fireEvent.click(screen.getByRole('button', {name: '标记已审阅'}))
  fireEvent.click(screen.getByText('命令记录与整个工作区 Git / 导出'))
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', {name: '导出所选已审阅补丁'}).disabled).toBe(false))
  expect(screen.getByRole<HTMLInputElement>('checkbox', {name: /选择 src\/second/}).checked).toBe(true)
})

it('aligns replacement lines whose contents start with two diff markers', async () => {
  const api = client()
  api.workspaceChangeDiff.mockResolvedValue({
    ...await api.workspaceChangeDiff(),
    diff: '--- a/file\n+++ b/file\n@@ -4 +9 @@\n---removed\n+++added\n',
    text_before: {utf8_bom: false, ends_with_newline: true},
    text_after: {utf8_bom: true, ends_with_newline: true},
  })
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  fireEvent.click(await screen.findByRole('button', {name: '两侧对照'}))
  const left = screen.getByText('---removed').closest('pre')!
  const right = screen.getByText('+++added').closest('pre')!
  expect(left.parentElement).toBe(right.parentElement)
  expect(left.textContent).toContain('4')
  expect(right.textContent).toContain('9')
  expect(screen.getByText('UTF-8 BOM：已添加')).toBeTruthy()
})

it('shows multi-task summary without guessing, blocks writes before verification, and holds selection on conflict (M08-01)', async () => {
  const api = client()
  const rowB = { ...row, change_id: 'chg_two', task_run_id: 'task_two', workspace_sequence: 2, path: 'src/b.ts' }
  let releaseInitial!: (value: unknown) => void
  api.workspaceChanges.mockReturnValueOnce(new Promise(resolve => { releaseInitial = resolve }))
  const view = render(<ChangesInspector active client={api as unknown as ApiClient} workspaceId='ws_one' sessionId='ses_one' />)
  expect(screen.getByText(/范围待核对/)).toBeTruthy()
  expect(screen.queryByRole('button', { name: '标记已审阅' })).toBeNull()

  // Multi-task response shows summary without guessing a single task ID
  await act(async () => releaseInitial({ ...page, items: [row, rowB] }))
  expect(screen.getByText(/多任务（2 项）/)).toBeTruthy()

  // Follow-latest with active selection holds target when a new task arrives, offering 有更新 · 查看最新任务
  api.workspaceChanges.mockResolvedValue({ ...page, items: [{ ...rowB, change_id: 'chg_only_b', task_run_id: 'task_two' }] })
  fireEvent.click(screen.getByRole('checkbox', { name: /选择 src\/a-very-long-name/ }))
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  expect(await screen.findByText(/已有新结果/)).toBeTruthy()
  expect(screen.getByText(row.path)).toBeTruthy()
  expect((screen.getByRole('button', { name: '标记已审阅' }) as HTMLButtonElement).disabled).toBe(true)

  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: '有更新 · 查看最新任务' }))
  })
  await waitFor(() => expect(screen.getByText('src/b.ts')).toBeTruthy())
  expect(screen.queryByText(row.path)).toBeNull()
  view.unmount()
})

it('does not steal focus on auto-expand, keeps manual collapse across refresh, and shows empty state clearly', async () => {
  const api = client()
  const outer = document.createElement('button')
  outer.textContent = 'outer focus'
  document.body.appendChild(outer)
  outer.focus()
  const view = render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  await screen.findByText('+<script>inert</script>')
  expect(document.activeElement).toBe(outer)

  fireEvent.click(screen.getByRole('button', { name: '收起' }))
  expect(screen.queryByText('+<script>inert</script>')).toBeNull()
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  expect(screen.queryByText('+<script>inert</script>')).toBeNull()
  expect(document.activeElement).not.toBe(screen.queryByRole('heading', { name: row.path }))

  api.workspaceChanges.mockResolvedValue({ ...page, items: [], uncovered_commands: 0 })
  view.rerender(<ChangesInspector {...props} currentTaskRunId="task_empty" client={api as unknown as ApiClient}/>)
  expect(await screen.findByText('本次任务没有可展示的文件修改。')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Git 未暂存差异' })).toBeNull()
  fireEvent.click(screen.getByText('命令记录与整个工作区 Git / 导出'))
  expect(screen.getByRole('button', { name: 'Git 未暂存差异' })).toBeTruthy()
  view.unmount()
  outer.remove()
})

it('never merges cross-gap edits, hides +0 -0 for unreliable stats, and drops late diff responses across task switches', async () => {
  const api = client()
  const gapRowA: WorkspaceChange = { ...row, change_id: 'chg_gap_1', path: 'src/gap.ts', added_lines: 0, removed_lines: 0, coverage: 'partial' }
  const gapRowB: WorkspaceChange = { ...row, change_id: 'chg_gap_2', workspace_sequence: 3, path: 'src/gap.ts', before: { ...manifest, sha256: 'f'.repeat(64) }, after: { ...manifest, sha256: '9'.repeat(64) } }
  let releaseSlowDiff!: (value: unknown) => void
  api.workspaceChanges.mockResolvedValueOnce({ ...page, items: [gapRowA, gapRowB] })
  api.workspaceChangeDiff.mockReturnValueOnce(new Promise(resolve => { releaseSlowDiff = resolve }))

  const view = render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  expect((await screen.findAllByText(/跨间隔修改不合并/)).length).toBe(2)
  expect(screen.getAllByRole('button', { name: '查看历史 Diff' })).toHaveLength(2)
  expect(screen.queryByText(/\+0\s*−0/)).toBeNull()
  fireEvent.click(screen.getAllByRole('button', { name: '查看历史 Diff' })[0])

  const taskBRow: WorkspaceChange = { ...row, change_id: 'chg_task_b', task_run_id: 'task_b', path: 'src/b.ts', added_lines: 1, removed_lines: 1 }
  api.workspaceChanges.mockResolvedValueOnce({ ...page, items: [taskBRow] })
  api.workspaceChangeDiff.mockResolvedValueOnce({
    change: taskBRow, before: taskBRow.before, after: taskBRow.after,
    diff: '--- a/src/b.ts\n+++ b/src/b.ts\n@@ -1 +1 @@\n-old b\n+new b',
    next_offset: null, complete: true, restore_support: 'ready',
  })
  view.rerender(<ChangesInspector {...props} currentTaskRunId="task_b" client={api as unknown as ApiClient}/>)
  await screen.findByText('+new b')

  await act(async () => releaseSlowDiff({
    change: gapRowA, before: gapRowA.before, after: gapRowA.after,
    diff: '@@ -1 +1 @@\n-stale a\n+stale a new',
    next_offset: null, complete: true, restore_support: 'ready',
  }))
  expect(screen.queryByText('+stale a new')).toBeNull()
  expect(screen.getByText('+new b')).toBeTruthy()
})

it('shows batch count with files and records, clears selection on 清空选择, blocks expired preview, and preserves review position on cancel', async () => {
  const api = client()
  const rowB: WorkspaceChange = { ...row, change_id: 'chg_b', workspace_sequence: 2, path: 'src/b.ts' }
  api.workspaceChanges.mockResolvedValue({ ...page, items: [row, rowB] })
  render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)

  await screen.findByText('src/b.ts')
  expect(screen.queryByRole('region', { name: '批量操作栏' })).toBeNull()
  fireEvent.click(screen.getByRole('checkbox', { name: /选择 src\/a-very-long-name/ }))
  expect(screen.getByRole('region', { name: '批量操作栏' }).textContent).toContain('已选 1 个文件（1 条修改记录）')
  fireEvent.click(screen.getByRole('button', { name: '清空选择' }))
  expect(screen.queryByRole('region', { name: '批量操作栏' })).toBeNull()

  fireEvent.click(screen.getAllByRole('button', { name: '查看历史 Diff' })[0])
  await screen.findByText('+<script>inert</script>')

  api.previewRestore.mockResolvedValueOnce({ ...operation, expires_at: '2000-01-01T00:00:00Z' })
  fireEvent.click(screen.getByRole('button', { name: '预览撤销' }))
  expect(await screen.findByText(/预览已过期/)).toBeTruthy()
  expect(screen.getByRole<HTMLButtonElement>('button', { name: '确认恢复 1 个文件' }).disabled).toBe(true)
  expect(screen.getByRole('button', { name: '重新预览' })).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: '取消' }))
  expect(screen.queryByRole('button', { name: '确认恢复 1 个文件' })).toBeNull()
  expect(screen.getByText('+<script>inert</script>')).toBeTruthy()
  expect(api.applyRestore).not.toHaveBeenCalled()
})

it('meets 320px single-file density budget, avoids duplicate headings, distinguishes pinned vs update vs conflict, and keeps actions in 更多操作', async () => {
  let measure: ResizeObserverCallback | undefined
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { measure = callback }
    observe() {}
    disconnect() {}
  })
  try {
    const api = {
      ...client(),
      pinChangeSnapshots: vi.fn().mockResolvedValue({pinned: ['chg_one']}),
      exportReviewedPatch: vi.fn().mockResolvedValue({
        patch: '--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n',
        patch_digest: 'e'.repeat(64),
        historical: true,
        complete: true,
        message: '已导出',
        versions: [{change_id: 'chg_one', row_version: 2, before_sha256: manifest.sha256, after_sha256: 'b'.repeat(64)}],
      }),
    }
    const cleanRow = {...row, path: 'src/a.py', added_lines: 1, removed_lines: 1}
    let reviewed = false
    api.workspaceChanges.mockImplementation(async () => ({
      ...page,
      uncovered_commands: 0,
      items: [reviewed ? {...cleanRow, review_state: 'reviewed' as const, row_version: 3} : cleanRow],
    }))
    api.reviewChanges.mockImplementation(async () => {
      reviewed = true
      return {reviewed: ['chg_one'], versions: {chg_one: 3}}
    })
    api.workspaceChangeDiff.mockResolvedValue({
      change: cleanRow,
      before: cleanRow.before,
      after: cleanRow.after,
      diff: '--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old\n+new',
      hunks: [{hunk_id: 'h'.repeat(64), before_start: 1, before_count: 1, after_start: 1, after_count: 1, excerpt: 'old -> new'}],
      next_offset: null,
      complete: true,
      restore_support: 'ready',
    })
    const onOpenFile = vi.fn()
    const view = render(<ChangesInspector {...props} onOpenFile={onOpenFile} client={api as unknown as ApiClient}/>)
    act(() => measure?.([{contentRect: {width: 320}} as ResizeObserverEntry], {} as ResizeObserver))
    await screen.findByText('+new')

    expect(screen.queryByText('任务代码变更')).toBeNull()
    expect(screen.getAllByRole('heading')).toHaveLength(1)
    expect(screen.getByText(/本次任务 · 待审阅/)).toBeTruthy()
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByText('选择要撤销的修改块')).toBeNull()
    expect(screen.queryByRole('button', {name: '打开当前文件'})).toBeNull()
    expect(screen.queryByRole('button', {name: '固定保留快照'})).toBeNull()

    const visibleButtons = view.container.querySelectorAll('button')
    expect(visibleButtons.length).toBeLessThanOrEqual(8)
    const totalNonSpaceChars = (view.container.textContent ?? '').replace(/\s+/g, '').length
    expect(totalNonSpaceChars).toBeLessThan(165)

    // Expand 更多操作 -> selection, open current file, pin snapshot, retention, versions are available
    fireEvent.click(screen.getByText('更多操作'))
    fireEvent.click(screen.getByRole('button', {name: '打开当前文件'}))
    expect(onOpenFile).toHaveBeenCalledWith({kind: 'workspace', path: 'src/a.py'})
    fireEvent.click(screen.getByRole('button', {name: '固定保留快照'}))
    await screen.findByText('所选恢复快照已固定保留。')
    expect(api.pinChangeSnapshots).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('checkbox', {name: /选择 src\/a\.py/}))
    expect(screen.queryByRole('region', {name: '批量操作栏'})).toBeNull()

    // Mark reviewed, expand ChangeDelivery, and export reviewed patch from single-file selection
    fireEvent.click(screen.getByRole('button', {name: '标记已审阅'}))
    await waitFor(() => expect(api.reviewChanges).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByText('命令记录与整个工作区 Git / 导出'))
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', {name: '导出所选已审阅补丁'}).disabled).toBe(false))
    fireEvent.click(screen.getByRole('button', {name: '导出所选已审阅补丁'}))
    await waitFor(() => expect(api.exportReviewedPatch).toHaveBeenCalledTimes(1))

    // Pinned view shows 已固定 · 任务 shortId
    const pinnedRow = {...cleanRow, task_run_id: 'task_pinned_12345678', review_state: 'reviewed' as const}
    api.workspaceChanges.mockResolvedValue({...page, uncovered_commands: 0, items: [pinnedRow]})
    const clearEvidenceTargets = vi.fn()
    view.rerender(
      <ChangesInspector
        {...props}
        target={{taskRunId: 'task_pinned_12345678'}}
        inspectorStore={{clearEvidenceTargets} as unknown as InspectorStore}
        client={api as unknown as ApiClient}
      />,
    )
    expect(await screen.findByText(/已固定 · 任务 12345678 · 已审阅/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', {name: '查看最新任务'}))
    expect(clearEvidenceTargets).toHaveBeenCalledTimes(1)
    view.unmount()
  } finally {
    vi.unstubAllGlobals()
  }

  // EvidenceSourceBar must not label a general conflict as 有更新 unless hasUpdate is true
  const bar = render(
    <EvidenceSourceBar
      compact
      mode="本次任务"
      conflict="一般作用域冲突"
      hasError
      pinned
      onLatest={() => {}}
    />,
  )
  expect(bar.getByRole('button', {name: '查看最新任务'})).toBeTruthy()
  expect(bar.queryByRole('button', {name: /有更新/})).toBeNull()
})

it('preserves earlier edits when a file is deleted/moved and recreated, breaks chains on target path and task boundary, and trusts complete diff counts', async () => {
  const api = client()
  const modA: WorkspaceChange = {...row, change_id: 'chg_mod_a', workspace_sequence: 1, path: 'src/a.ts'}
  const delA: WorkspaceChange = {...row, change_id: 'chg_del_a', workspace_sequence: 2, path: 'src/a.ts', operation: 'delete', after: {...manifest, exists: false, sha256: null, byte_size: 0, mode: null, snapshot_id: null}}
  const newA: WorkspaceChange = {...row, change_id: 'chg_new_a', workspace_sequence: 3, path: 'src/a.ts', operation: 'create', before: {...manifest, exists: false, sha256: null, byte_size: 0, mode: null, snapshot_id: null}}
  const modB: WorkspaceChange = {...row, change_id: 'chg_mod_b', workspace_sequence: 4, path: 'src/b.ts'}
  const moveToB: WorkspaceChange = {...row, change_id: 'chg_move_b', workspace_sequence: 5, path: 'src/c.ts', destination_path: 'src/b.ts', operation: 'move'}
  const modBAfter: WorkspaceChange = {...row, change_id: 'chg_mod_b2', workspace_sequence: 6, path: 'src/b.ts', before: moveToB.after, after: {...manifest, sha256: 'f'.repeat(64)}}
  const taskTwoA: WorkspaceChange = {...row, change_id: 'chg_t2_a', workspace_sequence: 7, task_run_id: 'task_two', path: 'src/a.ts', before: newA.after, after: {...manifest, sha256: '9'.repeat(64)}}

  api.workspaceChanges.mockResolvedValue({
    ...page,
    items: [taskTwoA, modBAfter, moveToB, modB, newA, delA, modA],
  })
  api.workspaceChangeDiff.mockResolvedValue({
    change: modA,
    before: modA.before,
    after: modA.after,
    diff: '--- a/src/a.ts\n+++ b/src/a.ts\n@@ -1,2 +1,3 @@\n-old1\n-old2\n+new1\n+new2\n+new3',
    next_offset: null,
    complete: true,
    restore_support: 'ready',
  })

  render(<ChangesInspector active workspaceId="ws_one" sessionId="ses_one" client={api as unknown as ApiClient}/>)
  await screen.findByText(/多任务（2 项）/)
  // All 4 groups for src/a.ts (mod, del, create, task_two mod) and 2 for src/b.ts (before/after move) remain present
  expect(screen.getAllByRole('button', {name: '查看历史 Diff'})).toHaveLength(7)
  expect(screen.getAllByText(/跨间隔修改不合并/).length).toBeGreaterThanOrEqual(4)

  // Complete diff line counts (+3 -2) replace missing row stats; truncated diff falls back to 行数未统计
  fireEvent.click(screen.getAllByRole('button', {name: '查看历史 Diff'})[0])
  await screen.findByText('+new3')
  expect(screen.getAllByText(/局部修改|替换/).some(el => el.textContent?.includes('+3 −2'))).toBe(true)

  api.workspaceChangeDiff.mockResolvedValueOnce({
    change: newA,
    before: newA.before,
    after: newA.after,
    diff: '@@ -0,0 +1,1 @@\n+partial',
    next_offset: 10,
    complete: false,
    restore_support: 'ready',
  })
  fireEvent.click(screen.getByRole('button', {name: '返回文件清单'}))
  fireEvent.click(screen.getAllByRole('button', {name: '查看历史 Diff'})[2])
  await screen.findByText('+partial')
  expect(screen.getAllByText(/行数未统计/).length).toBeGreaterThan(0)
})

it('provides retry on single-file load failure, never auto-expands unverified records, blocks partial conflicts, and labels whole-file restore direction honestly', async () => {
  const api = client()
  // 1. Mismatch task_run_id must NOT auto-expand
  api.workspaceChanges.mockResolvedValueOnce({...page, items: [{...row, task_run_id: 'task_wrong'}]})
  const view = render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
  expect(await screen.findByText(/归属不一致/)).toBeTruthy()
  expect(api.workspaceChangeDiff).not.toHaveBeenCalled()

  // 2. Single-file diff failure shows retry button and recovers
  const retryRow = {...row, task_run_id: 'task_retry'}
  api.workspaceChanges.mockResolvedValue({...page, items: [retryRow]})
  api.workspaceChangeDiff.mockRejectedValueOnce(new Error('diff unavailable'))
  view.rerender(<ChangesInspector {...props} currentTaskRunId="task_retry" client={api as unknown as ApiClient}/>)
  expect(await screen.findByText('diff unavailable')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', {name: '重试加载差异'}))
  await screen.findByText('+<script>inert</script>')

  // 3. Whole-file restore without preview_diff verifies matching historical path+versions with position-neutral text,
  // keeps hashes inside 版本与权限详情, and never disguises as preview_diff
  fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
  const previewCard = await screen.findByRole('region', {name: '恢复预览与结果'})
  expect(previewCard.textContent).toContain('恢复方向：将此文件恢复为修改前的内容')
  expect(previewCard.textContent).toMatch(/已核对路径与版本：将按对应历史变更反向恢复.*无逐行恢复预览/)
  expect(previewCard.textContent).not.toMatch(/上方历史|下方历史/)
  const visibleSummaryText = [...previewCard.querySelectorAll('h3, strong, span, p')]
    .filter(el => !el.closest('details'))
    .map(el => el.textContent ?? '')
    .join('\n')
  expect(visibleSummaryText).not.toContain(row.before.sha256!.slice(0, 10))
  expect(visibleSummaryText).not.toContain(row.after.sha256!.slice(0, 10))
  const detailsText = previewCard.querySelector('details')?.textContent ?? ''
  expect(detailsText).toContain('版本与权限详情')
  expect(detailsText).toContain(row.after.sha256!.slice(0, 10))
  expect(detailsText).toContain(row.before.sha256!.slice(0, 10))
  expect(previewCard.textContent).toContain('执行前会再次核对文件')
  expect(previewCard.textContent).toContain('Git 暂存区与提交历史不受影响')
  expect(screen.queryByLabelText('恢复结果差异')).toBeNull()

  // 4. Mismatched/unavailable whole-file preview explicitly marks missing line preview and blocks partial conflict
  api.previewRestore.mockResolvedValueOnce({
    ...operation,
    items: [
      {...operation.items[0], expected: {...manifest, sha256: 'z'.repeat(64)}},
      {...operation.items[0], path: 'src/other.ts', state: 'conflict', reason: '目标有冲突'},
    ],
  })
  fireEvent.click(screen.getByRole('button', {name: '取消'}))
  fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
  expect(await screen.findByText(/缺少逐行恢复预览/)).toBeTruthy()
  expect(screen.getByText(/不可执行部分写入/)).toBeTruthy()
  expect(screen.getByRole<HTMLButtonElement>('button', {name: '确认恢复 2 个文件'}).disabled).toBe(true)

  // 5. Preview expiring before apply click updates state via timer and refuses to write
  vi.useFakeTimers()
  try {
    const now = Date.now()
    api.previewRestore.mockResolvedValueOnce({
      ...operation,
      expires_at: new Date(now + 1000).toISOString(),
    })
    fireEvent.click(screen.getByRole('button', {name: '取消'}))
    fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    const confirmBtn = screen.getByRole<HTMLButtonElement>('button', {name: '确认恢复 1 个文件'})
    expect(confirmBtn.disabled).toBe(false)
    await act(async () => {
      vi.advanceTimersByTime(1100)
    })
    expect(screen.getByText(/预览已过期/)).toBeTruthy()
    expect(screen.getByRole<HTMLButtonElement>('button', {name: '确认恢复 1 个文件'}).disabled).toBe(true)
    expect(api.applyRestore).not.toHaveBeenCalled()
  } finally {
    vi.useRealTimers()
  }
})

it('shows accurate hash-free directions in 320px preview for create, delete, move, and partial hunk restore', async () => {
  let measure: ResizeObserverCallback | undefined
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { measure = callback }
    observe() {}
    disconnect() {}
  })
  try {
    const api = client()
    const createdRow: WorkspaceChange = {
      ...row,
      change_id: 'chg_create',
      path: 'src/created.ts',
      operation: 'create',
      before: {...manifest, exists: false, sha256: null, byte_size: 0, mode: null, snapshot_id: null},
    }
    api.workspaceChanges.mockResolvedValue({...page, uncovered_commands: 0, items: [createdRow]})
    api.workspaceChangeDiff.mockResolvedValue({
      change: createdRow,
      before: createdRow.before,
      after: createdRow.after,
      diff: '--- /dev/null\n+++ b/src/created.ts\n@@ -0,0 +1,2 @@\n+line1\n+line2',
      next_offset: null,
      complete: true,
      restore_support: 'ready',
    })
    api.previewRestore.mockResolvedValue({
      ...operation,
      items: [{
        ...operation.items[0],
        change_ids: ['chg_create'],
        path: 'src/created.ts',
        expected: createdRow.after,
        desired: createdRow.before,
      }],
    })

    const view = render(<ChangesInspector {...props} client={api as unknown as ApiClient}/>)
    act(() => measure?.([{contentRect: {width: 320}} as ResizeObserverEntry], {} as ResizeObserver))
    await screen.findByText('+line2')

    fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
    const createPreview = await screen.findByRole('region', {name: '恢复预览与结果'})
    expect(createPreview.textContent).toContain('将移除 src/created.ts 的新建内容')
    expect(createPreview.textContent).toContain('恢复方向：移除本次新建文件（修改前不存在）')
    expect(createPreview.textContent).toMatch(/已核对路径与版本：将按对应历史变更反向恢复（原历史 \+2 −0），无逐行恢复预览/)
    expect(createPreview.textContent).not.toMatch(/上方历史|下方历史/)
    const createBodyNoDetails = [...createPreview.querySelectorAll('h3, strong, span, p')]
      .filter(el => !el.closest('details'))
      .map(el => el.textContent ?? '')
      .join('\n')
    expect(createBodyNoDetails).not.toContain(createdRow.after.sha256!.slice(0, 10))
    expect(createPreview.querySelector('details')?.textContent).toContain(createdRow.after.sha256!.slice(0, 10))

    // Delete undo: recreate from pre-change snapshot
    const deletedRow: WorkspaceChange = {
      ...row,
      change_id: 'chg_delete',
      task_run_id: 'task_del',
      path: 'src/deleted.ts',
      operation: 'delete',
      after: {...manifest, exists: false, sha256: null, byte_size: 0, mode: null, snapshot_id: null},
    }
    api.workspaceChanges.mockResolvedValue({...page, uncovered_commands: 0, items: [deletedRow]})
    api.workspaceChangeDiff.mockResolvedValue({
      change: deletedRow,
      before: deletedRow.before,
      after: deletedRow.after,
      diff: '--- a/src/deleted.ts\n+++ /dev/null\n@@ -1 +0,0 @@\n-old line',
      next_offset: null,
      complete: true,
      restore_support: 'ready',
    })
    api.previewRestore.mockResolvedValue({
      ...operation,
      items: [{
        ...operation.items[0],
        change_ids: ['chg_delete'],
        path: 'src/deleted.ts',
        expected: deletedRow.after,
        desired: deletedRow.before,
      }],
    })
    view.rerender(<ChangesInspector {...props} currentTaskRunId="task_del" client={api as unknown as ApiClient}/>)
    await screen.findByText('-old line')
    fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
    const deletePreview = await screen.findByRole('region', {name: '恢复预览与结果'})
    expect(deletePreview.textContent).toContain('将重建 src/deleted.ts 的修改前内容')
    expect(deletePreview.textContent).toContain('恢复方向：从修改前快照重建此文件（当前不存在）')

    // Move undo: move current path back to pre-change path
    const movedRow: WorkspaceChange = {
      ...row,
      change_id: 'chg_move',
      task_run_id: 'task_move',
      path: 'src/old.ts',
      destination_path: 'src/new.ts',
      operation: 'move',
    }
    api.workspaceChanges.mockResolvedValue({...page, uncovered_commands: 0, items: [movedRow]})
    api.workspaceChangeDiff.mockResolvedValue({
      change: movedRow,
      before: movedRow.before,
      after: movedRow.after,
      diff: '',
      next_offset: null,
      complete: true,
      restore_support: 'ready',
    })
    api.previewRestore.mockResolvedValue({
      ...operation,
      items: [{
        ...operation.items[0],
        change_ids: ['chg_move'],
        path: 'src/new.ts',
        destination_path: 'src/old.ts',
      }],
    })
    view.rerender(<ChangesInspector {...props} currentTaskRunId="task_move" client={api as unknown as ApiClient}/>)
    await screen.findByText('src/old.ts → src/new.ts')
    fireEvent.click(screen.getByRole('button', {name: /预览撤销/}))
    const movePreview = await screen.findByRole('region', {name: '恢复预览与结果'})
    expect(movePreview.textContent).toContain('将恢复 src/new.ts → src/old.ts')
    expect(movePreview.textContent).toContain('恢复方向：将当前路径文件移回修改前路径')

    // Partial hunk restore: based on current disk content
    const hunks = [{hunk_id: 'h'.repeat(64), before_start: 1, before_count: 1, after_start: 1, after_count: 1, excerpt: 'a -> b'}]
    const hunkRow: WorkspaceChange = {...row, task_run_id: 'task_hunk'}
    api.workspaceChanges.mockResolvedValue({...page, uncovered_commands: 0, items: [hunkRow]})
    api.workspaceChangeDiff.mockResolvedValue({
      change: hunkRow,
      before: hunkRow.before,
      after: hunkRow.after,
      diff: '--- a/src/a.ts\n+++ b/src/a.ts\n@@ -1 +1 @@\n-a\n+b',
      hunks,
      next_offset: null,
      complete: true,
      restore_support: 'ready',
    })
    api.previewRestore.mockResolvedValue({
      ...operation,
      items: [{
        ...operation.items[0],
        hunk_ids: [hunks[0].hunk_id],
        preview_diff: '-b\n+a',
      }],
    })
    view.rerender(<ChangesInspector {...props} currentTaskRunId="task_hunk" client={api as unknown as ApiClient}/>)
    await screen.findByText('+b')
    fireEvent.click(screen.getByRole('button', {name: '按修改块撤销'}))
    fireEvent.click(await screen.findByRole('checkbox', {name: /修改块 1/}))
    fireEvent.click(screen.getByRole('button', {name: '预览撤销 1 个修改块'}))
    const hunkPreview = await screen.findByRole('region', {name: '恢复预览与结果'})
    expect(hunkPreview.textContent).toContain(`将撤销 ${row.path} 所选 1 个修改块`)
    expect(hunkPreview.textContent).toContain('恢复方向：基于当前磁盘内容仅撤销所选 1 个修改块')
    view.unmount()
  } finally {
    vi.unstubAllGlobals()
  }
})
