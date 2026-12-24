// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ApiClient } from '../api/client'
import type { TimelineItem } from '../api/chat'
import { ChatMessage } from './ChatMessage'

const item: TimelineItem = {
  item_id:'body', kind:'assistant_message', workspace_id:'w', session_id:'s',
  order_key:[1, 0, 0, 'body'], revision:1, source:{record_id:'r'}, content:null, content_ref:'content/r',
}

function view(chatContent: ApiClient['chatContent'], expanded: boolean, onExpand = () => {}) {
  return <ChatMessage item={item} client={{chatContent} as ApiClient} onTask={() => {}}
    expanded={expanded} onExpand={onExpand} />
}

afterEach(cleanup)

it('ignores a body that arrives after collapsing the message', async () => {
  let complete!: (value: {content: string}) => void
  const fetch = vi.fn(() => new Promise<{content: string}>(resolve => {complete = resolve}))
  const {rerender} = render(view(fetch, false, () => rerender(view(fetch, true))))
  fireEvent.click(screen.getByRole('button', {name:'加载完整正文'}))
  rerender(view(fetch, false))
  await act(async () => complete({content:'已经折叠的正文'}))
  expect(screen.queryByText('已经折叠的正文')).toBeNull()
  expect(screen.getByRole('button', {name:'加载完整正文'})).toHaveProperty('disabled', false)
})

it('clears the previous failure immediately when retrying the body', async () => {
  const fetch = vi.fn<ApiClient['chatContent']>().mockRejectedValueOnce(new Error('offline'))
    .mockImplementation(() => new Promise(() => {}))
  const {rerender} = render(view(fetch, false, () => rerender(view(fetch, true))))
  fireEvent.click(screen.getByRole('button', {name:'加载完整正文'}))
  await screen.findByRole('alert')
  fireEvent.click(screen.getByRole('button', {name:'加载完整正文'}))
  expect(screen.queryByRole('alert')).toBeNull()
  expect(fetch).toHaveBeenCalledTimes(2)
})
