// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PublishReview, publishBlockReason } from './PublishReview'

afterEach(cleanup)

const base = {
  frozenRevisionId: null,
  saveState: 'saved' as const,
  checkState: 'passed' as const,
  dirty: false,
  staleReasons: [],
  diagnostics: [],
  busy: false,
  unresolved: false,
  serverVersionAvailable: false,
  message: null,
  onCheck: vi.fn(),
  onUpdateDefinition: vi.fn(),
  onPublish: vi.fn(),
  onReconcile: vi.fn(),
  onUseServer: vi.fn(),
  onNewDraft: vi.fn(),
}

describe('PublishReview', () => {
  it('keeps check, version and save states separate and allows publish to save dirty input', () => {
    render(<PublishReview {...base} status="valid" dirty saveState="scheduled" checkState="idle" />)
    expect(screen.getByText('等待保存')).toBeTruthy()
    expect(screen.queryByText('检查：尚未检查')).toBeNull()
    expect(screen.queryByText('版本：尚未生成发布版本')).toBeNull()
    expect((screen.getByRole('button', { name: '发布模板版本' }) as HTMLButtonElement).disabled).toBe(false)
    expect(publishBlockReason({ status: 'valid', saveState: 'scheduled', checkState: 'idle', dirty: true, staleReasons: [], unresolved: false })).toContain('本地修改')
  })

  it('keeps definition updates in advanced actions while publishing stays visible', () => {
    const update = vi.fn()
    render(<PublishReview {...base} status="valid" onUpdateDefinition={update} />)
    const advanced = screen.getByText('高级操作').closest('details')!
    expect(advanced.open).toBe(false)
    expect(screen.getByRole('button', { name: '发布模板版本' }).closest('details')).toBeNull()
    fireEvent.click(advanced.querySelector('summary')!)
    expect(advanced.open).toBe(true)
    fireEvent.click(within(advanced).getByRole('button', { name: '更新模板配置' }))
    expect(update).toHaveBeenCalledOnce()
  })

  it('offers a new draft after freeze and explicit recovery for unresolved saves', () => {
    const { rerender } = render(<PublishReview {...base} status="frozen" frozenRevisionId="wrev_1" />)
    expect(screen.getByText('已发布').closest('details')).toBeNull()
    const diagnostics = screen.getByText('技术诊断信息').closest('details')!
    expect(diagnostics.open).toBe(false)
    expect(within(diagnostics).getByText('发布版本 · wrev_1')).toBeTruthy()
    expect(screen.getByRole('button', { name: '创建新草稿继续编辑' })).toBeTruthy()

    rerender(<PublishReview {...base} status="valid" unresolved />)
    expect(screen.getByRole('button', { name: '核对服务器结果' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '采用服务器版本' })).toBeNull()
    rerender(<PublishReview {...base} status="valid" unresolved serverVersionAvailable />)
    expect(screen.getByRole('button', { name: '采用服务器版本' })).toBeTruthy()
    expect((screen.getByRole('button', { name: '发布模板版本' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('renders a non-truncated issue locator button when diagnostics exist', () => {
    const onLocateIssues = vi.fn()
    render(
      <PublishReview
        {...base}
        status="invalid"
        checkState="blocked"
        diagnostics={[
          { severity: 'error', code: 'agent_version_unresolved', node_id: 'a', edge_id: null, message: 'missing' },
          { severity: 'error', code: 'access_mode_escalation', node_id: 'b', edge_id: null, message: 'write' },
          { severity: 'warning', code: 'unconsumed_outputs', node_id: 'c', edge_id: null, message: 'unused' },
        ]}
        onLocateIssues={onLocateIssues}
      />,
    )
    const locateBtn = screen.getByRole('button', { name: '3 项问题 · 查看并定位' })
    fireEvent.click(locateBtn)
    expect(onLocateIssues).toHaveBeenCalledOnce()
    const reason = screen.getByText('存在阻断问题；请先修复后再发布。')
    expect(reason.className).toContain('whitespace-normal')
    expect(reason.className).not.toContain('workflow-stale-label')
  })
})
