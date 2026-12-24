// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { EditorView } from '@codemirror/view'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../../api/client'
import { FileBufferStore } from '../../state/fileBuffer'
import { inspectorResources } from '../../state/inspectorResources'
import { InspectorStore, type FileTarget } from '../../state/inspector'
import type { DirtyGuard } from '../../state/navigation'
import { FileInspector } from './FileInspector'

const FILE = {
  path: 'docs/我的 文件.md',
  kind: 'file' as const,
  byte_size: 24,
  text: true,
  editable: true,
  preview: 'text' as const,
}
const SHA_A = 'a'.repeat(64)
const SHA_B = 'b'.repeat(64)

interface Call {
  path: string
  method: string
  body: Record<string, unknown> | null
}

function jsonResponse(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

function content(overrides: Record<string, unknown> = {}) {
  return {
    path: FILE.path,
    text: 'first\nsecond\nthird',
    revision: { sha256: SHA_A, size: 24, mtime_ns: 0 },
    bom: false,
    newline: 'lf',
    ...overrides,
  }
}

describe('FileInspector', () => {
  let container: HTMLDivElement
  let root: Root
  let calls: Call[]
  let client: ApiClient
  let buffers: FileBufferStore
  let inspector: InspectorStore
  let onOpenFile: (target: FileTarget) => void
  let guards: DirtyGuard[]

  let restoreObjectUrl: () => void

  beforeEach(() => {
    inspectorResources.clear()
    calls = []
    guards = []
    container = document.createElement("div")
    document.body.appendChild(container)
    root = createRoot(container)
    inspector = new InspectorStore()
    // jsdom 没有对象 URL：这里只补齐浏览器能力，预览逻辑本身不被打桩。
    const originalCreate = URL.createObjectURL
    const originalRevoke = URL.revokeObjectURL
    let counter = 0
    URL.createObjectURL = () => `blob:test/${(counter += 1)}`
    URL.revokeObjectURL = () => {}
    restoreObjectUrl = () => {
      URL.createObjectURL = originalCreate
      URL.revokeObjectURL = originalRevoke
    }
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
    inspectorResources.clear()
    restoreObjectUrl()
  })

  function makeClient(handler: (call: Call) => Response | Promise<Response>) {
    return new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (url, init) => {
        const call: Call = {
          path: String(url),
          method: init?.method ?? 'GET',
          body: typeof init?.body === 'string' ? JSON.parse(init.body) : null,
        }
        calls.push(call)
        return handler(call)
      },
    })
  }

  function textHandler(overrides: {
    info?: Record<string, unknown>
    content?: Record<string, unknown>
    put?: (call: Call) => Response | Promise<Response>
  } = {}) {
    return (call: Call): Response | Promise<Response> => {
      if (call.method === 'PUT') {
        if (overrides.put) return overrides.put(call)
        return jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: content(), mutation: null, disposition: 'accepted' })
      }
      if (call.path.includes('/files/info')) {
        return jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: { ...FILE, ...overrides.info } })
      }
      return jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: content(overrides.content) })
    }
  }

  // 编辑器是按需加载的 chunk：冲刷微任务后再让出一个宏任务，测试不必猜时序。
  const settle = async (rounds = 8) => {
    await act(async () => {
      for (let index = 0; index < rounds; index += 1) await Promise.resolve()
      await new Promise(resolve => setTimeout(resolve, 0))
      for (let index = 0; index < rounds; index += 1) await Promise.resolve()
    })
  }

  const render = async (
    target: Parameters<typeof FileInspector>[0]['target'],
    options: { withBuffers?: boolean } = {},
  ) => {
    buffers = new FileBufferStore(client)
    const store = options.withBuffers === false ? undefined : buffers
    await act(async () => {
      root.render(
        <FileInspector
          active
          target={target}
          client={client}
          workspaceId='ws_1'
          sessionId='ses_root'
          onOpenFile={onOpenFile}
          fileBuffers={store}
          inspectorStore={inspector}
          registerGuard={guard => {
            guards.push(guard)
            return () => {
              guards.splice(guards.indexOf(guard), 1)
            }
          }}
        />,
      )
      await Promise.resolve()
    })
    await settle()
  }

  const editor = () => container.querySelector('.cm-editor') as HTMLElement
  const editorView = () => EditorView.findFromDOM(editor())
  const editorText = () => editorView()?.state.doc.toString() ?? ''
  const waitForEditor = async () => {
    await waitFor(() => expect(container.querySelector('.cm-editor')).not.toBeNull())
  }

  it('shows source bar and read-only source with target line, without an edit toolbar', async () => {
    client = makeClient(textHandler({ info: { path: 'docs/code.py' }, content: { path: 'docs/code.py' } }))
    await render({ path: 'docs/code.py', line: 3 })
    await waitForEditor()
    const header = container.querySelector('header')!
    expect(header.textContent).toContain('当前文件 · docs/code.py')
    expect(header.textContent).toContain('当前文件 · 只读')
    expect(header.textContent).toContain('第 3 行')
    expect(screen.getByRole('button', { name: '复制路径' })).toBeTruthy()
    expect(editorText()).toBe('first\nsecond\nthird')
    expect(editorView()?.state.selection.main.head).toBe('first\nsecond\n'.length)
    expect(container.querySelector('[contenteditable="true"]')).toBeNull()
    await userEvent.setup().click(screen.getByRole('button', { name: '来源详情' }))
    expect(screen.getByRole('button', { name: '刷新' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /保存|编辑|放弃|预览/ })).toBeNull()
    expect(calls.some(call => call.method !== 'GET')).toBe(false)
  })

  it('keeps the real file first and only falls back on explicit 404 not_found', async () => {
    client = makeClient(call => {
      if (call.path.includes('/files/info')) {
        if (decodeURIComponent(call.path).includes('notes:12')) {
          return jsonResponse({ error: { code: 'not_found', message: '路径不存在' } }, 404)
        }
        return jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: { ...FILE, path: 'notes' } })
      }
      return jsonResponse({
        schema_version: 1,
        workspace_id: 'ws_1',
        file: {
          path: 'notes',
          text: 'a\nb\nc',
          revision: { sha256: SHA_A, size: 5, mtime_ns: 0 },
          bom: false,
          newline: 'lf',
        },
      })
    })
    await render({ path: 'notes:12', line: 12, fallbackPath: 'notes' })
    await settle()
    await waitForEditor()
    expect(decodeURIComponent(calls[0].path)).toContain('notes:12')
    expect(container.querySelector('header')?.textContent).toContain('notes')
    expect(container.querySelector('header')?.textContent).toContain('第 12 行')
    expect(editorText()).toBe('a\nb\nc')
  })

  it('reads notes:12 directly when it exists without trying fallback', async () => {
    client = makeClient(textHandler({ info: { path: 'notes:12' }, content: { path: 'notes:12', text: 'real\nline2' } }))
    await render({ path: 'notes:12', line: 12, fallbackPath: 'notes' })
    await waitForEditor()
    expect(calls.every(c => decodeURIComponent(c.path).includes('notes%3A12') || decodeURIComponent(c.path).includes('notes:12'))).toBe(true)
    expect(calls.some(c => c.path.includes('path=notes&') || c.path.endsWith('path=notes'))).toBe(false)
    expect(container.querySelector('header')?.textContent).toContain('notes:12')
    expect(container.querySelector('header')?.textContent).toContain('第 12 行')
  })

  it.each([
    ['403 forbidden', () => jsonResponse({ error: { code: 'forbidden', message: '拒绝访问' } }, 403)],
    ['503 unavailable', () => jsonResponse({ error: { code: 'unavailable', message: '服务忙' } }, 503)],
    ['network error', () => Promise.reject(new TypeError('Failed to fetch'))],
    ['timeout', () => Promise.reject(new DOMException('timed out', 'TimeoutError'))],
  ])('does not fall back when info fails with %s', async (_label, reply) => {
    client = makeClient(call => {
      if (call.path.includes('/files/info')) return reply()
      return jsonResponse({})
    })
    await render({ path: 'notes:12', line: 12, fallbackPath: 'notes' })
    await settle()
    expect(calls).toHaveLength(1)
    expect(decodeURIComponent(calls[0].path)).toContain('notes:12')
    expect(container.querySelector('header')?.textContent).toContain('notes:12')
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
  })

  it('keeps original path and retry when info succeeds but content fails', async () => {
    client = makeClient(call => {
      if (call.path.includes('/files/info')) {
        return jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: { ...FILE, path: 'notes:12' } })
      }
      return jsonResponse({ error: { code: 'not_found', message: '正文不可读' } }, 404)
    })
    await render({ path: 'notes:12', line: 12, fallbackPath: 'notes' })
    await settle()
    expect(calls.filter(c => decodeURIComponent(c.path).endsWith('path=notes'))).toHaveLength(0)
    expect(container.querySelector('header')?.textContent).toContain('notes:12')
    expect(container.textContent).toContain('路径已存在，正文读取失败')
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
  })

  it('explains both candidates when both notes:12 and notes are missing', async () => {
    client = makeClient(() => jsonResponse({ error: { code: 'not_found', message: '路径不存在' } }, 404))
    await render({ path: 'notes:12', line: 12, fallbackPath: 'notes' })
    await settle()
    expect(container.textContent).toContain('notes:12')
    expect(container.textContent).toContain('notes')
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
  })

  it('ignores stale 404 from previous target after switching target', async () => {
    let releaseOld!: () => void
    const oldGate = new Promise<void>(resolve => { releaseOld = resolve })
    client = makeClient(async call => {
      if (decodeURIComponent(call.path).includes('notes:12')) {
        await oldGate
        return jsonResponse({ error: { code: 'not_found', message: '路径不存在' } }, 404)
      }
      if (call.path.includes('/files/info')) {
        return jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: { ...FILE, path: 'other.py' } })
      }
      return jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: content({ path: 'other.py', text: 'print(1)' }) })
    })
    await act(async () => {
      buffers = new FileBufferStore(client)
      root.render(<FileInspector active target={{ path: 'notes:12', line: 12, fallbackPath: 'notes' }} client={client} workspaceId='ws_1' sessionId='ses_root' fileBuffers={buffers} inspectorStore={inspector} />)
      await Promise.resolve()
    })
    await act(async () => {
      root.render(<FileInspector active target={{ path: 'other.py' }} client={client} workspaceId='ws_1' sessionId='ses_root' fileBuffers={buffers} inspectorStore={inspector} />)
      await Promise.resolve()
    })
    await settle()
    await act(async () => { releaseOld(); await Promise.resolve() })
    await settle()
    expect(calls.some(c => decodeURIComponent(c.path).endsWith('path=notes'))).toBe(false)
    expect(container.querySelector('header')?.textContent).toContain('other.py')
  })

  it('keeps keyboard search and line numbers in the read-only source view', async () => {
    client = makeClient(textHandler({ info: {path: 'docs/code.py'}, content: {path: 'docs/code.py'} }))
    await render({path: 'docs/code.py'})
    await waitForEditor()
    const content = editorView()!.contentDOM
    expect(editor().querySelector('.cm-lineNumbers')).toBeTruthy()
    const mod = /Mac/.test(navigator.platform) ? {metaKey: true} : {ctrlKey: true}
    fireEvent.keyDown(content, {key: 'a', code: 'KeyA', ...mod})
    expect(editorView()?.state.selection.main.to).toBe(editorText().length)
    fireEvent.keyDown(content, {key: 'f', code: 'KeyF', ...mod})
    const search = await screen.findByRole('textbox', {name: /find/i})
    expect(search).toBeTruthy()
    expect(content.getAttribute('contenteditable')).toBe('false')
  })

  it('reports an unreadable path instead of pretending to have content', async () => {
    client = makeClient(() => jsonResponse({ error: { code: 'not_found', message: '路径不存在' } }, 404))
    await render({ path: 'missing.md' })
    expect(container.textContent).toContain('路径不存在')
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
  })

  it('labels a non-text file instead of decoding it', async () => {
    client = makeClient(call =>
      call.path.includes('/files/info')
        ? jsonResponse({
            schema_version: 1,
            workspace_id: 'ws_1',
            file: { ...FILE, path: 'logo.png', text: false, editable: false, preview: 'image', byte_size: 2048 },
          })
        : jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: content() }),
    )
    await render({ path: 'logo.png' })
    expect(screen.queryByRole('button', { name: /保存|编辑|放弃|预览/ })).toBeNull()
    expect(container.querySelector('[data-file-preview="image"]')).toBeTruthy()
    expect(container.querySelector('[data-source-editor]')).toBeNull()
  })

  it('shows the historical source as delivery snapshot without reading the current file or triggering fallback', async () => {
    const opened: FileTarget[] = []
    onOpenFile = target => opened.push(target)
    client = makeClient(call => {
      if (call.path.includes('/task-artifacts/')) {
        return jsonResponse({
          content: '@@ -1 +1 @@',
          truncated: false,
          byte_size: 12,
          encoding: 'utf8',
          content_kind: 'text',
          name: 'app.py',
          path: 'src/app.py',
          mime: 'text/x-diff',
          preview: 'text',
        })
      }
      return jsonResponse({}, 404)
    })
    await render({ artifactId: 'art_1', label: 'src/app.py', path: 'src/app.py', taskRunId: 'task_1', fallbackPath: 'should_not_use' })
    await settle()
    await waitFor(() => expect(container.textContent).toContain('@@ -1 +1 @@'))
    expect(container.querySelector('header')?.textContent).toContain('历史差异 · src/app.py')
    expect(container.querySelector('[data-source-editor]')).toBeNull()
    expect(screen.queryByRole('button', { name: /保存|编辑|放弃|预览/ })).toBeNull()
    expect(opened).toEqual([])
    expect(calls.every(call => call.path.includes('/task-artifacts/'))).toBe(true)
  })

  it('shows historical HTML source without starting a browser preview', async () => {
    client = makeClient(call => {
      if (call.path.includes('/previews')) {
        return jsonResponse({
          schema_version: 1,
          workspace_id: 'ws_1',
          preview_id: 'pv_1',
          url: 'http://127.0.0.1:9/pv_1/index.html',
          entry_path: 'index.html',
          revision: 'a'.repeat(64),
          missing: [],
          total_bytes: 30,
          files: [],
        })
      }
      if (call.path.includes('/task-artifacts/')) {
        return jsonResponse({
          content: '<div id="root"></div>',
          truncated: false,
          byte_size: 30,
          encoding: 'utf8',
          content_kind: 'text',
          name: 'index.html',
          path: 'index.html',
          mime: 'text/html',
          preview: 'html',
        })
      }
      return jsonResponse({}, 404)
    })
    await render({
      artifactId: 'art_html1',
      label: 'index.html',
      path: 'index.html',
      taskRunId: 'task_1',
      workflowRunId: 'wrun_1',
    })
    await settle()
    expect(calls.some(call => call.path.includes('/previews'))).toBe(false)
    expect(container.querySelector('iframe')).toBeNull()
    await waitFor(() => expect(container.textContent).toContain('<div id="root"></div>'))
  })

  it('explains that nothing is selected yet and offers return/pick actions', async () => {
    client = makeClient(call => {
      if (call.path.includes('/files/tree')) {
        return jsonResponse({
          schema_version: 1,
          workspace_id: 'ws_1',
          path: '.',
          entries: [{ name: 'README.md', path: 'README.md', kind: 'file', size: 12 }],
        })
      }
      return jsonResponse({}, 404)
    })
    const opened: FileTarget[] = []
    onOpenFile = target => opened.push(target)
    await render(undefined)
    expect(container.textContent).toContain('未选择文件')
    expect(screen.getByRole('button', { name: '返回代码变更' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '查看任务产物' })).toBeTruthy()

    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: '浏览工作区文件' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'README.md' })).toBeTruthy())
    await user.click(screen.getByRole('button', { name: 'README.md' }))
    expect(opened).toEqual([{ kind: 'workspace', path: 'README.md' }])
  })

  it('gives distinct titles for current content vs historical diff and explains forbidden/too_large errors with return actions', async () => {
    client = makeClient(textHandler({ info: { path: 'src/app.py' }, content: { path: 'src/app.py', text: 'print(1)' } }))
    await render({ path: 'src/app.py' })
    expect(container.querySelector('h2')?.textContent).toBe('当前文件 · src/app.py')
    expect(container.textContent).not.toContain('当前会话 · 当前文件')
    await userEvent.setup().click(screen.getByRole('button', { name: '来源详情' }))
    expect(container.textContent).toContain('当前工作区')

    client = makeClient(call =>
      call.path.includes('/files/info')
        ? jsonResponse({ error: { code: 'forbidden', message: '策略禁止访问' } }, 403)
        : jsonResponse({}, 404),
    )
    await render({ path: '.env.secret' })
    expect(container.textContent).toContain('权限受限')
    expect(screen.getByRole('button', { name: '返回代码变更' })).toBeTruthy()

    client = makeClient(call =>
      call.path.includes('/files/info')
        ? jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: { ...FILE, path: 'huge.log' } })
        : jsonResponse({ error: { code: 'too_large', message: '超过 2 MiB 上限' } }, 413),
    )
    await render({ path: 'huge.log' })
    expect(container.textContent).toContain('超出只读预览上限')
    expect(screen.getByRole('button', { name: '重选文件' })).toBeTruthy()
  })

  it('renders Markdown directly without edit controls or draft chrome', async () => {
    client = makeClient(textHandler({ content: { text: '# 标题\n\n正文' } }))
    await render({ path: FILE.path })
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('标题')
    expect(container.querySelector('[data-source-view]')).toBeNull()
    expect(screen.queryByRole('button', { name: /保存|编辑|放弃|预览/ })).toBeNull()
    expect(container.textContent).not.toContain('草稿')
  })

  function htmlHandler(extra: {
    missing?: string[]
    previewFailure?: boolean
  } = {}) {
    return (call: Call): Response | Promise<Response> => {
      if (call.method === 'DELETE') {
        return jsonResponse({ schema_version: 1, released: true })
      }
      if (call.path.includes('/previews')) {
        if (extra.previewFailure) {
          return jsonResponse({ error: { code: 'invalid', message: '预览集合超过 20 MiB 上限' } }, 400)
        }
        return jsonResponse({
          schema_version: 1,
          workspace_id: 'ws_1',
          preview_id: 'prev_1',
          url: 'http://127.0.0.1:5555/prev_1/docs/page.html',
          entry_path: 'docs/page.html',
          revision: SHA_A,
          missing: extra.missing ?? [],
          total_bytes: 2048,
          files: [{ path: 'docs/page.html', media_type: 'text/html', byte_size: 2048 }],
        })
      }
      if (call.path.includes('/files/info')) {
        return jsonResponse({
          schema_version: 1,
          workspace_id: 'ws_1',
          file: { ...FILE, path: 'docs/page.html', preview: 'text' },
        })
      }
      if (call.method === 'PUT') {
        return jsonResponse({
          schema_version: 1,
          workspace_id: 'ws_1',
          file: {
            path: 'docs/page.html',
            text: '<h1>saved</h1>',
            revision: { sha256: SHA_B, size: 15, mtime_ns: 0 },
            bom: false,
            newline: 'lf',
          },
          mutation: null,
          disposition: 'accepted',
        })
      }
      return jsonResponse({
        schema_version: 1,
        workspace_id: 'ws_1',
        file: {
          path: 'docs/page.html',
          text: '<h1>hi</h1>',
          revision: { sha256: SHA_A, size: 12, mtime_ns: 0 },
          bom: false,
          newline: 'lf',
        },
      })
    }
  }

  it('shows highlighted HTML source directly and never builds a preview', async () => {
    client = makeClient(htmlHandler())
    await render({ path: 'docs/page.html' })
    await waitForEditor()
    expect(editorText()).toBe('<h1>hi</h1>')
    expect(container.querySelector('.cm-line span')).not.toBeNull()
    expect(container.querySelector('iframe')).toBeNull()
    expect(calls.some(call => call.path.includes('/previews'))).toBe(false)
    expect(screen.queryByRole('button', { name: /保存|编辑|放弃|预览/ })).toBeNull()
    expect(container.querySelector('[contenteditable="true"]')).toBeNull()
  })

  it('asks before replacing the target and keeps the draft when the user cancels', async () => {
    client = makeClient(textHandler())
    await render({ path: FILE.path })
    act(() => buffers.setDraft({ workspaceId: 'ws_1', sessionId: 'ses_root' }, FILE.path, 'unsaved'))
    expect(guards).toHaveLength(1)
    expect(guards[0].isDirty()).toBe(true)

    let verdict: boolean | null = null
    await act(async () => {
      void guards[0].confirmLeave().then(allowed => {
        verdict = allowed
      })
      await Promise.resolve()
    })
    expect(screen.getByRole('dialog', { name: '未保存的文件' })).toBeTruthy()
    await userEvent.setup().click(screen.getByRole('button', { name: '取消' }))
    await settle()
    expect(verdict).toBe(false)
    expect(buffers.buffer({ workspaceId: 'ws_1', sessionId: 'ses_root' }, FILE.path).draftText).toBe('unsaved')

    await act(async () => {
      void guards[0].confirmLeave().then(allowed => {
        verdict = allowed
      })
      await Promise.resolve()
    })
    await userEvent.setup().click(screen.getByRole('button', { name: '放弃草稿并继续' }))
    await settle()
    expect(verdict).toBe(true)
    expect(buffers.hasDirty()).toBe(false)
  })

  it('reports a leftover draft when saving before leaving cannot finish', async () => {
    client = makeClient(call =>
      call.method === 'PUT'
        ? jsonResponse({ error: { code: 'stale', message: '文件已变化' } }, 409)
        : call.path.includes('/files/info')
          ? jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: FILE })
          : jsonResponse({ schema_version: 1, workspace_id: 'ws_1', file: content() }),
    )
    await render({ path: FILE.path })
    act(() => buffers.setDraft({ workspaceId: 'ws_1', sessionId: 'ses_root' }, FILE.path, 'unsaved'))
    await act(async () => {
      void guards[0].confirmLeave()
      await Promise.resolve()
    })
    await userEvent.setup().click(screen.getByRole('button', { name: '保存并继续' }))
    await settle()
    const dialog = screen.getByRole('dialog', { name: '未保存的文件' })
    expect(within(dialog).getByRole('alert').textContent).toContain('仍有未保存或未核对的草稿')
    expect(buffers.buffer({ workspaceId: 'ws_1', sessionId: 'ses_root' }, FILE.path).draftText).toBe('unsaved')
  })
})
