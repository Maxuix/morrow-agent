// @vitest-environment jsdom
import { cleanup, render, waitFor } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { resolveDocumentHref } from './inlineLinks'
import { MarkdownBody } from './MarkdownBody'

it('resolves a document-relative link against the viewed file directory', () => {
  const html = renderToStaticMarkup(
    <MarkdownBody
      text={'[b](b.md:12) 与 [c](../c.md)'}
      basePath="docs/guide"
      onOpenFile={() => {}}
    />,
  )
  expect(html).toContain('docs/guide/b.md')
  expect(html).toContain('docs/c.md')
})

it('marks a historical body link as the current workspace version', () => {
  const html = renderToStaticMarkup(
    <MarkdownBody text={'[a](a.md)'} basePath="docs" historical onOpenFile={() => {}} />,
  )
  expect(html).toContain('历史正文')
  expect(html).toContain('docs/a.md')
})

it('keeps chat markdown workspace-relative', () => {
  const html = renderToStaticMarkup(
    <MarkdownBody text={'[a](src/a.py)'} onOpenFile={() => {}} />,
  )
  expect(html).toContain('src/a.py')
  expect(html).not.toContain('历史正文')
})

it('leaves absolute, fragment, scheme and escaping references untouched', () => {
  expect(resolveDocumentHref('docs', '/root.md')).toBe('/root.md')
  expect(resolveDocumentHref('docs', '#part')).toBe('#part')
  expect(resolveDocumentHref('docs', 'https://example.com/x')).toBe('https://example.com/x')
  expect(resolveDocumentHref('docs', '../../escape.md')).toBe('../../escape.md')
  expect(resolveDocumentHref(undefined, 'a.md')).toBe('a.md')
  expect(resolveDocumentHref('docs', './sub/./b.md')).toBe('docs/sub/b.md')
})

afterEach(cleanup)

it('keeps a highlighted code node mounted across streaming appends', async () => {
  const fence = '```js\nconst answer = 1\n```'
  const view = render(<MarkdownBody text={fence} />)
  const code = view.container.querySelector('.chat-code code')!
  await waitFor(() => expect(code.querySelector('.tok-keyword')?.textContent).toBe('const'))
  for (const suffix of ['\n\n下', '\n\n下一段 **正文**']) {
    view.rerender(<MarkdownBody text={fence + suffix} />)
    expect(view.container.querySelector('.chat-code code')).toBe(code)
    expect(code.querySelector('.tok-keyword')?.textContent).toBe('const')
  }
})

it('highlights the current code and language immediately once the module is loaded', async () => {
  const view = render(<MarkdownBody text={'```js\nconst before = 1\n```'} />)
  await waitFor(() => expect(view.container.querySelector('.tok-keyword')?.textContent).toBe('const'))
  view.rerender(<MarkdownBody text={'```py\nreturn after\n```'} />)
  const code = view.container.querySelector('.chat-code code')!
  expect(code.textContent).toBe('return after')
  expect(code.querySelector('.tok-keyword')?.textContent).toBe('return')
  view.rerender(<MarkdownBody text={'```text\nreturn after\n```'} />)
  expect(code.textContent).toBe('return after')
  expect(code.querySelector('.tok-keyword')).toBeNull()
})
