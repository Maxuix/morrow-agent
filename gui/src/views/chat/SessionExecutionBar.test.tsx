// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { chatExecution, workflowExecution } from '../../parallel-fixtures/execution'
import { SessionExecutionBar } from './SessionExecutionBar'

afterEach(cleanup)

it('disables chat pause without a transport while leaving workflow pause available', () => {
  const chat = chatExecution({allowed_actions: ['pause', 'stop']})
  const workflow = workflowExecution()
  const onPause = vi.fn()
  const props = {items: [chat, workflow], onPause, onStop: vi.fn(), onResume: vi.fn()}
  const {rerender} = render(<SessionExecutionBar {...props} canPauseChat={false}/>)
  expect(screen.getByRole<HTMLButtonElement>('button', {name: '暂停'}).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', {name: '暂停工作流'}))
  expect(onPause).toHaveBeenLastCalledWith(workflow)
  rerender(<SessionExecutionBar {...props} canPauseChat/>)
  fireEvent.click(screen.getByRole('button', {name: '暂停'}))
  expect(onPause).toHaveBeenLastCalledWith(chat)
})

it('shows that a stop is settling even after its button is gone', () => {
  const stopping = chatExecution({state: 'stopping', allowed_actions: []})
  render(<SessionExecutionBar items={[stopping]} canPauseChat onPause={vi.fn()} onResume={vi.fn()} onStop={vi.fn()}/>)
  expect(screen.getByRole('status').textContent).toBe('正在停止…')
  expect(screen.queryByRole('button', {name: '停止'})).toBeNull()
})
