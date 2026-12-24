// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { FileLink, CopyButton } from './markdownParts'
import { MarkdownBody } from './MarkdownBody'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

it('resets a successful copy after two seconds', async () => {
  userEvent.setup()
  vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()
  vi.useFakeTimers()
  render(<CopyButton text="正文" label="复制结果"/>)
  await act(async () => fireEvent.click(screen.getByRole('button', {name:'复制结果'})))
  act(() => vi.advanceTimersByTime(1999))
  expect(screen.getByRole('button', {name:'已复制'})).toBeTruthy()
  act(() => vi.advanceTimersByTime(1))
  expect(screen.getByRole('button', {name:'复制结果'})).toBeTruthy()
})

it('clears the feedback timer when the copy button unmounts', async () => {
  userEvent.setup()
  vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()
  vi.useFakeTimers()
  const {unmount} = render(<CopyButton text="正文"/>)
  await act(async () => fireEvent.click(screen.getByRole('button', {name:'复制'})))
  expect(vi.getTimerCount()).toBe(1)
  unmount()
  expect(vi.getTimerCount()).toBe(0)
})

it('renders ordinary chat file links cleanly as a.py while clarifying current workspace file in accessible name and title', () => {
  const onOpenFile = vi.fn()
  const view = render(<MarkdownBody text={'查看 [a.py](a.py) 的实现'} onOpenFile={onOpenFile} />)
  const link = screen.getByRole('button', { name: /a\.py.*当前工作区文件/ })
  expect(link.textContent).toBe('a.py')
  expect(link.getAttribute('title')).toContain('当前工作区文件')
  expect(view.container.textContent).toBe('查看 a.py 的实现')
  expect(view.container.textContent).not.toContain('（')
  fireEvent.click(link)
  expect(onOpenFile).toHaveBeenCalledWith({ kind: 'workspace', path: 'a.py' })
})

it('keeps explicit label clean without visible parenthetical noise even when markCurrentFile is set', () => {
  const view = render(<FileLink label="a.py" href="src/a.py" onOpenFile={() => {}} markCurrentFile />)
  const link = screen.getByRole('button', { name: /a\.py.*当前文件/ })
  expect(link.textContent).toBe('a.py')
  expect(view.container.textContent).toBe('a.py')
})
