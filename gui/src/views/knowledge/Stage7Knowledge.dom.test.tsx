// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import type { ApiClient } from '../../api/client'
import { KnowledgeLibraryPage } from './KnowledgeLibraryPage'

afterEach(cleanup)
function show(knowledgeQuery: (resource: string, options: { identity?: string; cursor?: string }) => Promise<unknown>, focus?: 'learning' | 'promotions') {
  render(<KnowledgeLibraryPage client={{ knowledgeQuery } as unknown as ApiClient}
    connected mutate={async () => true} refresh={0} onChanged={() => {}} focus={focus} />)
}
const empty = { items: [], next_cursor: null }
const policy = { policy: { mode: 'review_only', row_version: 1 } }

it('23-04 retries proposals and follows their own cursor with the removal target', async () => {
  let fail = true
  show(async (key, options) => {
    if (key === 'learning-status') return policy
    if (key !== 'proposals') return empty
    if (fail) { fail = false; throw new Error() }
    const id = options.cursor ?? 'first'
    return { items: [{ proposal_id: id, status: 'proposed', operation: { operation: 'remove', preference_id: id } }], next_cursor: options.cursor ? null : 'item51' }
  }, 'learning')
  fireEvent.click(await screen.findByText('重试加载偏好'))
  await screen.findByText(/移除规则 first/)
  fireEvent.click(screen.getByText('下一页'))
  await screen.findByText(/移除规则 item51/)
})

it('24-03/04 keeps the selected skill detail when an older request finishes last', async () => {
  const items = ['alpha', 'beta'].map(id => ({ candidate_id: id, semantic_key: id, status: 'proposed', candidate_type: 'skill_candidate', origin_review_id: 'rev1' }))
  let finish!: () => void
  const late = new Promise<void>(resolve => { finish = resolve })
  show(async (key, options) => {
    if (key === 'learning-status') return policy
    if (key !== 'candidates') return empty
    if (!options.identity) return { ...empty, items }
    if (options.identity === 'alpha') await late
    return { candidate: { ...items.find(i => i.candidate_id === options.identity), proposed_payload: { title: 'skill-' + options.identity } }, target: {}, conflicts: [], evidence: [] }
  }, 'learning')
  fireEvent.click(await screen.findByText(/alpha ·/))
  fireEvent.click(screen.getByText(/beta ·/))
  await screen.findByText('skill-beta')
  await act(async () => { finish(); await late })
  expect(screen.queryByText('skill-alpha')).toBeNull()
  expect(screen.getByText(/仅记录接受/)).toBeDefined()
})

it('24-04 identifies the reversed activation and reaches later recovery operations', async () => {
  show(async (key, options) => {
    if (key === 'activations') return { ...empty, items: [{ activation_id: 'a1', status: 'reversed' }, { activation_id: 'a2', status: 'active', reverses_activation_id: 'a1' }] }
    return options.cursor ? { ...empty, items: [{ operation_id: 'p51', target: 'later', status: 'prepared' }] } : { items: [], next_cursor: 'more' }
  }, 'promotions')
  await screen.findByText(/激活后已撤销/)
  await screen.findByText(/撤销并恢复配置 · a1/)
  fireEvent.click(screen.getByText('下一页'))
  await screen.findByText('later')
})

it('25-02 loads evidence only on demand and distinguishes an error from empty evidence', async () => {
  const head = { knowledge_id: 'k1', row_version: 1, semantic_key: 'demo', status: 'active' }
  let fail = true
  show(async (_, options) => {
    if (!options.identity) return { ...empty, items: [{ head }] }
    if (fail) { fail = false; throw new Error('offline') }
    return { head, evidence: [{ evidence_id: 'e', source_kind: 'user_turn', excerpt_redacted: 'trace' }] }
  })
  fireEvent.click(await screen.findByText('查看来源'))
  await screen.findByText(/offline/)
  fireEvent.click(screen.getByText('查看来源'))
  await screen.findByText(/trace/)
})

it('25-03 prepends an earlier window while keeping the current statement', async () => {
  const head = { knowledge_id: 'k1', row_version: 33, semantic_key: 'test', status: 'active' }
  show(async (_, options) => {
    if (!options.identity) return { ...empty, items: [{ head, current_revision: { statement: 'current' }, evidence_count: 1 }] }
    const revision = options.cursor ? 1 : 2
    return { head, evidence: [], next_cursor: options.cursor ? null : '2',
      timeline: [{ knowledge_revision_id: 'r' + revision, revision, statement: 'statement' + revision }] }
  })
  fireEvent.click(await screen.findByText('查看来源'))
  fireEvent.click(await screen.findByText('加载更早修订'))
  await screen.findByText(/第 1 版/)
  expect(screen.getByText(/第 2 版/)).toBeDefined()
  expect(screen.getByText('current')).toBeDefined()
  expect(screen.queryByText('加载更早修订')).toBeNull()
})
