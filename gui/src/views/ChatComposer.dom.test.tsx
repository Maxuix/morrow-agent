// @vitest-environment jsdom
import { useState } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act, fireEvent, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ChatCapabilities } from '../api/chat'
import { ApiClient } from '../api/client'
import { useAttachments } from '../state/attachments'
import { AttachmentComposer } from './AttachmentComposer'
import { ChatComposer, type ChatCommand } from './ChatComposer'

const capabilities: ChatCapabilities = {
  interaction_protocol_version: 1,
  workspace_id: 'ws_1',
  features: {},
  limits: {text_chars: 8000},
  execution_ready: true,
}

const commands: ChatCommand[] = [
  {name: '/workflow', acceptsArguments: true, requiresArguments: true, label: '生成当前任务计划'},
  {name: '/plan', acceptsArguments: true, requiresArguments: true, label: '别名'},
]

function Harness({onCommand}: {onCommand: (command: string, fullText?: string) => void}) {
  const [text, setText] = useState('')
  return <ChatComposer
    text={text}
    onText={setText}
    onSend={() => {}}
    active={false}
    pending={false}
    ready
    capabilities={capabilities}
    commands={commands}
    onCommand={onCommand}
    onStop={() => {}}
  />
}

describe('ChatComposer DOM command menu', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => {
      root.unmount()
    })
    container.remove()
  })

  it('fills the required argument command and keeps focus without submitting', async () => {
    const onCommand = vi.fn()
    const user = userEvent.setup()
    act(() => {
      root.render(<Harness onCommand={onCommand} />)
    })

    await user.type(screen.getByLabelText('消息输入'), '/')

    expect(screen.getByLabelText('命令菜单')).toBeTruthy()
    expect(screen.getByRole('button', {name: /生成当前任务计划.*\/workflow/})).toBeTruthy()
    expect(screen.getByRole('button', {name: /别名.*\/plan/})).toBeTruthy()

    await user.click(screen.getByRole('button', {name: /生成当前任务计划.*\/workflow/}))

    expect(onCommand).not.toHaveBeenCalled()
    expect(screen.getByLabelText('消息输入')).toHaveProperty('value', '/workflow ')
    await user.keyboard('梳理模块{Enter}')
    expect(onCommand).toHaveBeenCalledExactlyOnceWith('/workflow', '/workflow 梳理模块')
  })

  it('02.3: searches alias to single command entry, groups plus menu, and preserves draft on close', async () => {
    const onCommand = vi.fn()
    const onSend = vi.fn()
    const user = userEvent.setup()
    const groupedCommands: ChatCommand[] = [
      {name: '/workflow', aliases: ['/plan'], acceptsArguments: true, requiresArguments: true, label: '生成工作流计划'},
      {name: '/plan', aliasOf: '/workflow', acceptsArguments: true, requiresArguments: true, label: '生成工作流计划（/workflow 别名）'},
      {name: '/use-workflow', label: '在对话中运行已发布模板'},
      {name: '/workflows', shortcut: true, label: '打开工作流模板管理'},
    ]
    function GroupedHarness() {
      const [text, setText] = useState('')
      return <ChatComposer
        text={text}
        onText={setText}
        onSend={onSend}
        active={false}
        pending={false}
        ready
        canAttach
        onPickFiles={() => {}}
        capabilities={capabilities}
        commands={groupedCommands}
        onCommand={onCommand}
        onStop={() => {}}
      />
    }
    act(() => {
      root.render(<GroupedHarness />)
    })

    const input = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
    await user.type(input, '/plan')
    const menu = screen.getByRole('region', {name: '命令菜单'})
    expect(menu.querySelectorAll('.chat-command-grid > button.editor-button')).toHaveLength(1)
    expect(screen.getByRole('button', {name: /生成工作流计划.*\/workflow.*别名 \/plan/})).toBeTruthy()
    // Closing menu with Escape preserves draft and never sends.
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('region', {name: '命令菜单'})).toBeNull()
    expect(input.value).toBe('/plan')
    expect(onCommand).not.toHaveBeenCalled()
    expect(onSend).not.toHaveBeenCalled()

    // Plus menu groups context/attachments first and project entries separately.
    await user.clear(input)
    await user.type(input, '保留草稿')
    await user.click(screen.getByRole('button', {name: '添加内容'}))
    const plusMenu = screen.getByRole('menu', {name: '输入工具'})
    expect(plusMenu.textContent).toContain('附件与上下文')
    expect(plusMenu.textContent).toContain('项目工具与管理入口')
    await user.keyboard('{Escape}')
    expect(input.value).toBe('保留草稿')
    expect(onSend).not.toHaveBeenCalled()
  })

  it('dismisses a text-triggered slash menu on an outside pointer press', () => {
    act(() => root.render(<><Harness onCommand={vi.fn()} /><button>外部</button></>))
    const input = screen.getByLabelText('消息输入')
    fireEvent.change(input, {target: {value: '/help'}})
    expect(screen.getByLabelText('命令菜单')).toBeTruthy()
    fireEvent.pointerDown(screen.getByRole('button', {name: '外部'}))
    expect(screen.queryByLabelText('命令菜单')).toBeNull()
    expect(input).toHaveProperty('value', '/help')
  })

  it('uses the existing text as the objective from the first-level menu', async () => {
    const onCommand = vi.fn()
    const user = userEvent.setup()
    act(() => {
      root.render(<Harness onCommand={onCommand} />)
    })

    const input = screen.getByLabelText('消息输入')
    await user.type(input, '梳理模块')
    await user.click(screen.getByRole('button', {name: '添加内容'}))
    await user.click(screen.getByRole('menuitem', {name: /生成工作流计划/}))
    expect(input).toHaveProperty('value', '/workflow 梳理模块')
    expect(onCommand).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', {name: '发送'}))
    expect(onCommand).toHaveBeenCalledExactlyOnceWith('/workflow', '/workflow 梳理模块')
  })

  it('02.3: references a workspace file using keyboard only via @ suggestions', async () => {
    const user = userEvent.setup()
    const client = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async input => {
        const url = String(input)
        if (url.includes('/files/search?')) {
          return Response.json({ files: [{ path: 'src/app.ts', name: 'app.ts', byte_size: 42 }], truncated: false, scanned: 1, limit: 20 })
        }
        return Response.json({
          attachment_id: 'att_1',
          session_id: 'ses_1',
          name: 'src/app.ts',
          media_type: 'text/plain',
          byte_size: 42,
          state: 'ready',
          revision: 1,
          reason: null,
          reference: { version: 1, attachment_id: 'att_1', content_digest: 'sha', representation_id: 'rep', representation_digest: 'def' },
        })
      },
    })
    function FileHarness() {
      const [text, setText] = useState('')
      const attachments = useAttachments(client, 'ws_1', 'ses_1', {
        file_bytes: 1024 * 1024,
        message_files: 5,
        text_chars: 8000,
        pdf_pages: 10,
        media_types: ['text/plain'],
      })
      return (
        <ChatComposer
          text={text}
          onText={setText}
          onSend={() => {}}
          active={false}
          pending={false}
          ready
          canAttach
          capabilities={{ ...capabilities, features: { attachments: { available: true } } }}
          commands={[]}
          onCommand={() => {}}
          onStop={() => {}}
          accessories={
            <AttachmentComposer
              client={client}
              workspace="ws_1"
              session="ses_1"
              text={text}
              onText={setText}
              attachments={attachments}
              imageSupported={false}
              disabled={false}
            />
          }
        />
      )
    }
    act(() => {
      root.render(<FileHarness />)
    })
    const input = screen.getByLabelText<HTMLTextAreaElement>('消息输入')
    await user.click(input)
    await user.type(input, '@app')
    const fileBtn = await screen.findByRole('button', { name: /src\/app\.ts/ })
    await user.keyboard('{ArrowDown}')
    expect(document.activeElement).toBe(fileBtn)
    await user.keyboard('{Enter}')
    expect(input.value).toBe('')
  })
})
