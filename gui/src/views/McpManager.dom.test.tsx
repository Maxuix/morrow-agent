// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../api/client'
import { McpManager, redactMcpArgv } from './McpManager'

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
}

describe('06.3 McpManager and redaction regression', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
  })

  it('redacts sensitive CLI flags, inline assignments, and token prefixes', () => {
    expect(redactMcpArgv([
      '--port', '8080',
      '--token', 'super-secret-token',
      '--api-key=secret-key-val',
      'sk-1234567890abcdef',
      'Bearer tok_abcdef12',
    ])).toEqual([
      '--port', '8080',
      '--token', '***',
      '--api-key=***',
      '***',
      'Bearer ***',
    ])
  })

  it('shows add-first empty state without empty pager, groups editor fields, explains unlaunchable visibility, and previews redacted command', async () => {
    const user = userEvent.setup()
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        if (url.includes('/v1/mcp-management')) {
          return json({ scope: 'workspace', revision: 1, digest: 'a'.repeat(64), servers: [], next_cursor: null })
        }
        return json({})
      },
    })

    await act(async () => {
      root.render(<McpManager client={api} scope="workspace" refresh={0} />)
    })

    await waitFor(() => screen.getByText('尚未配置 MCP 服务'))
    expect(screen.queryByRole('button', { name: '下一页' })).toBeNull()

    await user.click(screen.getByRole('button', { name: '添加 MCP 服务' }))
    expect(screen.getByRole('region', { name: '启动命令' })).toBeDefined()
    expect(screen.getByRole('region', { name: '能访问什么' })).toBeDefined()
    expect(screen.getByRole('region', { name: '保存后' })).toBeDefined()

    // Unlaunchable visibility explains concrete reason without silently widening permission.
    await user.type(screen.getByLabelText('MCP可执行文件'), '/usr/local/bin/mcp')
    expect((screen.getByLabelText('MCP工作区可见性') as HTMLSelectElement).value).toBe('none')
    expect(screen.getByText(/不可启动：工作区可见性为“无访问”/)).toBeDefined()
    expect(screen.getByText(/不会自动放宽权限/)).toBeDefined()

    // Redacted command & scope preview before saving.
    await user.type(screen.getByLabelText('MCP启动参数'), '--token\nmy-secret-value\n--mode=safe')
    const preview = screen.getByLabelText('保存前确认预览')
    expect(preview.textContent).toContain('/usr/local/bin/mcp --token *** --mode=safe')
    expect(preview.textContent).not.toContain('my-secret-value')
    expect(preview.textContent).toContain('当前工作区（保存后默认停用）')
    expect(preview.textContent).toContain('当前工作区目录')
  })
})
