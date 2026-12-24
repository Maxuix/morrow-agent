// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DraftStorage, OutboxStorage } from '../state/chat'
import { ConnectionBanner, redactTechnicalDetail } from './ConnectionBanner'

describe('ConnectionBanner (01.3)', () => {
  afterEach(() => {
    cleanup()
    sessionStorage.clear()
    vi.restoreAllMocks()
  })

  it('shows primary retry, draft state, unknown task warning, and redacted copyable details when offline', async () => {
    const user = userEvent.setup()
    const onRetry = vi.fn()
    new DraftStorage(sessionStorage).write('ws_1', 'ses_1', '未发送的草稿内容')
    new OutboxStorage(sessionStorage).write('ws_1', 'ses_1', {
      client_message_id: 'msg_1',
      text: '已发送待核对',
      intent: 'send',
    })
    const clipboard = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()

    render(
      <ConnectionBanner
        connection="offline"
        onRetry={onRetry}
        storage={sessionStorage}
        unknownTasksCount={1}
        technicalDetail="GET /v1/meta?token=secret123 failed with Bearer my-jwt-token and sk-secretkey999"
      />,
    )

    expect(screen.getAllByText('暂时连不上本地服务')).toHaveLength(1)
    expect(screen.getByText('连接恢复前无法确认任务状态。不会自动重发。')).toBeDefined()
    expect(screen.getByText(/已保留 1 份未发草稿/)).toBeDefined()
    expect(screen.getByText(/1 条已发送消息待核对/)).toBeDefined()
    expect(screen.queryByText(/已知草稿状态/)).toBeNull()

    const retryBtn = screen.getByRole('button', { name: '重试连接' })
    retryBtn.focus()
    expect(document.activeElement).toBe(retryBtn)
    await user.click(retryBtn)
    expect(onRetry).toHaveBeenCalledTimes(1)

    await user.click(screen.getByText('技术详情'))
    await user.click(screen.getByRole('button', { name: '复制技术详情' }))
    expect(clipboard).toHaveBeenCalledTimes(1)
    const copied = clipboard.mock.calls[0]?.[0] ?? ''
    expect(copied).not.toContain('secret123')
    expect(copied).not.toContain('my-jwt-token')
    expect(copied).not.toContain('sk-secretkey999')
    expect(copied).toContain('<redacted>')
    expect(redactTechnicalDetail('api_key=abc12345')).toBe('api_key=<redacted>')
  })

  it('does not claim or misreport drafts when none exist', () => {
    render(
      <ConnectionBanner
        connection="offline"
        onRetry={() => {}}
        storage={sessionStorage}
        unknownTasksCount={0}
      />,
    )
    expect(screen.getAllByText('暂时连不上本地服务')).toHaveLength(1)
    expect(screen.getByText('连接恢复前无法确认任务状态。不会自动重发。')).toBeDefined()
    expect(screen.queryByText(/草稿/)).toBeNull()
    expect(screen.queryByText(/已知草稿状态/)).toBeNull()
    expect(screen.queryByText(/待核对/)).toBeNull()
  })
})
