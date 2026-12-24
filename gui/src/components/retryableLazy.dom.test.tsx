// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Suspense, useEffect, useState } from 'react'
import { NavigationStore } from '../state/navigation'
import { AppErrorBoundary, ModuleLoadError } from './ErrorBoundary'
import { retryableLazy } from './retryableLazy'

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {})
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  window.history.replaceState(null, '', '/')
})

it('retries a rejected import while preserving the page, route, input and dirty guard', async () => {
  const load = vi.fn()
    .mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module'))
    .mockResolvedValue({ default: () => <p>Loaded editor</p> })
  const Editor = retryableLazy(load)
  const navigation = new NavigationStore('#/editor/workflows')
  function Page() {
    const [draft, setDraft] = useState('unsaved text')
    useEffect(() => {
      const stop = navigation.start()
      const unregister = navigation.registerDirtyGuard({ isDirty: () => true, confirmLeave: async () => false })
      return () => { unregister(); stop() }
    }, [])
    return <>
      <input aria-label="Draft" value={draft} onChange={event => setDraft(event.target.value)} />
      <Suspense fallback={<p>Loading…</p>}><Editor /></Suspense>
    </>
  }
  render(<AppErrorBoundary><Page /></AppErrorBoundary>)
  const input = screen.getByLabelText('Draft') as HTMLInputElement
  fireEvent.change(input, { target: { value: 'keep my draft' } })
  await screen.findByText('界面加载失败')
  expect(load).toHaveBeenCalledTimes(1)
  const unloadWhileFailed = new Event('beforeunload', { cancelable: true })
  window.dispatchEvent(unloadWhileFailed)
  expect(unloadWhileFailed.defaultPrevented).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: '重试加载' }))
  await screen.findByText('Loaded editor')
  expect(load).toHaveBeenCalledTimes(2)
  expect(screen.getByLabelText('Draft')).toBe(input)
  expect(input.value).toBe('keep my draft')
  expect(window.location.hash).toBe('#/editor/workflows')
  const unload = new Event('beforeunload', { cancelable: true })
  window.dispatchEvent(unload)
  expect(unload.defaultPrevented).toBe(true)
})

it('keeps persistent import failure visible and makes one attempt per explicit retry', async () => {
  const load = vi.fn().mockRejectedValue(new Error('network unavailable'))
  const Editor = retryableLazy(load)
  render(<Suspense fallback={<p>Loading…</p>}><Editor /></Suspense>)
  await screen.findByText('界面加载失败')
  expect(load).toHaveBeenCalledTimes(1)
  fireEvent.click(screen.getByRole('button', { name: '重试加载' }))
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2))
  expect(await screen.findByRole('button', { name: '重新加载页面' })).toBeTruthy()
  expect(load).toHaveBeenCalledTimes(2)
})

it('retries ordinary render errors without reimporting a successfully loaded module', async () => {
  let broken = true
  const load = vi.fn().mockResolvedValue({ default: () => {
    if (broken) throw new Error('render failed')
    return <p>Recovered render</p>
  } })
  const Editor = retryableLazy(load)
  render(<Suspense fallback={<p>Loading…</p>}><Editor /></Suspense>)
  await screen.findByText('界面渲染出错')
  broken = false
  fireEvent.click(screen.getByRole('button', { name: '重试渲染' }))
  await screen.findByText('Recovered render')
  expect(load).toHaveBeenCalledTimes(1)
})

it('offers page reload without a misleading retry when no module loader is available', () => {
  function Broken(): never { throw new ModuleLoadError('missing loader') }
  render(<AppErrorBoundary><Broken /></AppErrorBoundary>)
  expect(screen.queryByRole('button', { name: '重试加载' })).toBeNull()
  expect(screen.getByRole('button', { name: '重新加载页面' })).toBeTruthy()
})

it('requires explicit page reload for Vite CSS failure instead of rendering without styles', async () => {
  const load = vi.fn().mockRejectedValue(new Error('Unable to preload CSS for /assets/editor.css'))
  const Editor = retryableLazy(load)
  render(<Suspense fallback={<p>Loading…</p>}><Editor /></Suspense>)
  await screen.findByText('界面加载失败')
  expect(screen.queryByRole('button', { name: '重试加载' })).toBeNull()
  expect(screen.getByRole('button', { name: '重新加载页面' })).toBeTruthy()
  expect(screen.getByText(/样式资源加载失败/).textContent).toContain('未保存的输入')
  expect(load).toHaveBeenCalledTimes(1)
})
